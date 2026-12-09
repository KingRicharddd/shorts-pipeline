"""The engine: job lifecycle, lanes, the scan sweep, and every action the interface can ask for.

Threads
  dispatcher : starts queued jobs whenever a lane has room (woken by every change)
  scan       : checks enabled channels one at a time while Start is on, then rests until the next sweep;
               "Scan now" gets one sweep even while Start is off (the network call runs with the lock released)
  job-N-...  : one per working job, runs the stage's `work(job, ctx)`
  regen-...  : one per chunk regeneration the user asked for (runs regardless of the Start switch)
  topic      : one topic search at a time, asked for by the user (runs regardless of the Start switch, starts no job)
  rerender-N : a Short at Review being rendered again with the user's edits (runs regardless of the Start switch;
               the job is `working` at Assemble meanwhile, so it holds the one render slot like any other render)
  sounds     : measures the user's sound folder after it is first listed (see sfx.py)

Locking: one re-entrant lock (the store's) guards all state; `self.cond` is a Condition on it. Workers
never hold it while sleeping, and nothing holds it across file work that a slow drive could stall (copying
an approved video, deleting a job's folders, making a folder). Anything that changes state calls
`_changed()`, which bumps `version` and wakes the dispatcher, the scan loop, parked workers and the live feed.

A stage that fails is tried again by the engine itself (`_failed`): three tries in all, with a wait before each
retry during which the job is `queued` and holds no lane. A failure only the user can cure, or the third in a row,
makes the job `stuck` and writes a problem report (report.py). See "When a stage fails" in the README.

Pause behaviour (Start switch off): nothing new starts, the scan sweep stops, and every in-flight
worker parks inside its next `ctx.progress()` call. The job KEEPS status `working` (and keeps its
lane slot) while parked, so pressing Start resumes it exactly where it was. Only a restart of the
engine puts `working` jobs back to `queued`.
"""
from __future__ import annotations

import errno
import json
import logging
import math
import os
import re
import shutil
from dataclasses import replace
import threading
import time
import traceback
import urllib.parse
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from . import __version__, assemble, breakdown, chgames, clips, edit, footage, games, house, ideas, links, localvoice, popups, tiktok, research as research_mod, master, match, own, places, procs, publish, qc, report, retime, rewrite, scan, seed, sfx, shots, topics, trace, voice
from .errors import ApiError, EngineStopping, Failure, JobCancelled, StageFailed
from .samples import REWRITES, SOURCE_BEATS, SOURCE_HOOK
from .stages import STAGES, JobInfo, Stage
from .store import Store

log = logging.getLogger("engine")

DEFAULT_PARALLEL = 2
DAILY_GOAL = 3  # Shorts to finish in a day; shown as a count, never enforced
MAX_PARALLEL = 4
SCAN_INTERVAL = 30 * 60.0  # seconds of rest between full sweeps of the channel list
SCAN_PAUSE = 1.0           # seconds between two channels, to stay polite to YouTube
REGEN_SECONDS = 3.0
# How long a stop waits for a voice take that is already being bought. The charge is made when the take is asked
# for, so ending the Higgsfield tool early saves nothing and loses the audio. Takes measured 2 to 12 s each
# (2026-11-30); a minute covers a slow one without holding a quit for the tool's own five-minute limit.
PURCHASE_GRACE = 60.0
REGEN_INTERRUPTED = "Regeneration was interrupted. Press Regenerate to try again."
# Automatic retry. A stage gets MAX_TRIES tries in a row: the first, then one after each wait in RETRY_WAITS (seconds;
# long enough for a brief outage to pass, short enough that nobody is left wondering). The count belongs to one job at
# one stage and starts afresh when the job moves on, is sent back, or the user presses Retry.
MAX_TRIES = 3
RETRY_WAITS = (20.0, 60.0)
SCRIPT_STAGE = 2
VOICE_STAGE = 3

# The model each thinking stage sends its work to (OpenRouter ids). Changed with POST /api/settings {"models": {...}}.
DEFAULT_MODELS = {"breakdown": breakdown.DEFAULT_MODEL, "script": rewrite.DEFAULT_MODEL,
                  "shots": shots.DEFAULT_MODEL, "footage": footage.DEFAULT_MODEL, "match": match.DEFAULT_MODEL,
                  "topics": topics.DEFAULT_MODEL, "research": research_mod.DEFAULT_MODEL, "qc": qc.DEFAULT_MODEL}

# What the settings screen offers per thinking stage: (OpenRouter id, plain name, cost note). The stage's default is the
# recommended one and the only one run through this app. Every id was on OpenRouter's public list on 2026-12-01.
# Breakdown lists Gemini only: it is the one family that can watch a YouTube link. Match looks at still frames, which
# every model listed for it can do.
_CHEAP = [("google/gemini-3.1-flash-lite", "Gemini 3.1 Flash-Lite", "cheap"),
          ("google/gemini-3.5-flash-lite", "Gemini 3.5 Flash-Lite", "cheap, newer"),
          ("anthropic/claude-haiku-5.5", "Claude Haiku 5.5", "cheapest"),
          ("openai/gpt-6-luna", "GPT-6 Luna", "cheapest")]
MODEL_CHOICES: dict[str, list[tuple[str, str, str]]] = {
    "breakdown": [("google/gemini-3.1-flash-lite", "Gemini 3.1 Flash-Lite", "about a cent per Short"),
                  ("google/gemini-3.5-flash-lite", "Gemini 3.5 Flash-Lite", "a little more, newer"),
                  ("google/gemini-3.8-flash", "Gemini 3.8 Flash", "about 3x the cost"),
                  ("google/gemini-3.1-pro-preview", "Gemini 3.1 Pro", "about 8x the cost")],
    "script": [("anthropic/claude-sonnet-5.5", "Claude Sonnet 5.5", "about a cent per Short"),
               ("anthropic/claude-opus-5.5", "Claude Opus 5.5", "twice the cost"),
               ("openai/gpt-6.2-sol", "GPT-6.2 Sol", "same cost"),
               ("google/gemini-3.8-flash", "Gemini 3.8 Flash", "under half the cost"),
               ("anthropic/claude-haiku-5.5", "Claude Haiku 5.5", "cheapest")],
    "shots": _CHEAP,
    "footage": _CHEAP,
    "match": _CHEAP,
    "topics": _CHEAP,
    # Research is a web search run by OpenRouter ($0.007) plus the model's reading of the results. Tried 2026-12-02 on
    # one story: Haiku kept 8 of 8 facts after the checks in research.py, Flash-Lite 4 of 8 (it reworded and added a date).
    "research": [("anthropic/claude-haiku-5.5", "Claude Haiku 5.5", "about a cent per short Short"),
                 ("google/gemini-3.1-flash-lite", "Gemini 3.1 Flash-Lite", "same cost, fewer facts survive the checks"),
                 ("openai/gpt-6-luna", "GPT-6 Luna", "same cost, not tried")],
    "qc": _CHEAP,   # the check of the finished video looks at still frames, like Match
}

Scanner = Callable[[dict[str, Any]], scan.ChannelCheck]


def _real_scanner(ch: dict[str, Any]) -> scan.ChannelCheck:
    found = scan.check_channel(ch["handle"], ch["channel_id"])
    # The feed gives no lengths; the Shorts that will be offered get theirs from their own pages, for the card.
    flagged = [s for s, _multiple, flag in scan.score(found.shorts, datetime.now(timezone.utc)) if flag]
    found.lengths = scan.lengths([s.video_id for s in flagged])
    rec = chgames.read(ch.get("games"))
    if chgames.filtering(rec):   # only some of this creator's games are taken: find out what the new over-performers are about
        ask = [s for s in flagged if s.video_id not in rec["videos"]]
        if ask:
            try:
                got = chgames.ask(ask)
                found.games, found.games_cost = got["games"], got["cost"]
            except Exception as e:   # the Shorts are then let through unsorted: better one offer too many than one missed
                log.warning("scan: the games of %s's new Shorts could not be worked out: %s", ch["handle"], e)
    return found


GameScanner = Callable[[dict[str, Any]], tuple[dict[str, str], float]]


def _real_game_scanner(ch: dict[str, Any]) -> tuple[dict[str, str], float]:
    """The games of a channel's latest Shorts (its feed holds fifteen): (video id -> game, what the request cost)."""
    got = chgames.ask(scan.check_channel(ch["handle"], ch["channel_id"]).shorts)
    return got["games"], got["cost"]
MAX_SCRIPT_CHARS = 50_000
START_OF = {"restart": "all", "restart_voice": "voice", "restart_edit": "edit"}   # the Start again actions, and how much each makes again
ACTIONS = ("pick", "skip", "remove", "approve", "retry", "rewrite", "regen_chunk", "remaster", "rerender", "kit", "restart", "restart_voice", "restart_edit", "close", "reopen")
KEPT_TAKES = 3     # earlier takes of a voice clip that are kept to go back to
MIN_SHOT = 0.3     # seconds: the shortest a shot may be made by hand in the editor
OLD_JOB = "Made by an older version. Render it again to edit."
RENDERING = "The video is being rendered again. Try again when it has finished."
FRAMES_AT_ONCE = 4  # thumbnails cut at the same time; a timeline asks for dozens together
FRAMES_TIDY_EVERY = 300  # thumbnails served between two tidyings of their folder (places.trim_frames); it is also tidied at startup


def normalise_handle(raw: Any) -> str:
    """`@handle`, `handle`, or a youtube.com/@handle link -> `@handle`. Raises ApiError(400) otherwise."""
    s = raw.strip() if isinstance(raw, str) else ""
    if not s:
        raise ApiError(400, "Enter a channel handle or link.")
    m = re.search(r"youtube\.com/(@[^/?#\s]+)", s, re.I)
    if m:
        name = m.group(1)[1:]
    elif re.search(r"youtube\.com|youtu\.be", s, re.I):
        raise ApiError(400, "Use the channel's @handle or a youtube.com/@handle link.")
    else:
        name = s.lstrip("@")
    name = urllib.parse.unquote(name)
    if not name:
        raise ApiError(400, "Enter a channel handle or link.")
    if not re.fullmatch(r"[\w.\-]{1,100}", name):
        raise ApiError(400, "That does not look like a channel handle.")
    return "@" + name


def _folder_trouble(e: BaseException) -> bool:
    """True for an error that says a file or folder is not there, may not be written to, or has no room: what only
    the user can put right. A network error is an OSError too, but names no file."""
    return (isinstance(e, OSError) and not isinstance(e, (ConnectionError, TimeoutError)) and bool(getattr(e, "filename", None))
            and (isinstance(e, (FileNotFoundError, PermissionError, NotADirectoryError)) or e.errno in (errno.ENOSPC, errno.EROFS, errno.EACCES, errno.ENOENT)))


IDEA_MIN, IDEA_MAX = 12, 1500   # characters an idea may have: enough to name a subject, short enough to be a direction and not a script
IDEA_CHANNEL = "Your idea"


def idea_text(value: Any) -> str:
    """The idea on a job row ({"text"}), whatever state the row is in; "" when the job has a source Short."""
    return value["text"] if isinstance(value, dict) and isinstance(value.get("text"), str) else ""


def idea_title(text: str) -> str:
    """A card title for an idea: its first sentence or line, cut at a word when it runs long."""
    first = re.split(r"(?<=[.!?])\s|\n", text.strip(), maxsplit=1)[0].strip().rstrip(".")
    if len(first) > 90:
        first = first[:90].rsplit(" ", 1)[0].rstrip(",;:") + "…"
    return first or "Your idea"


def idea_video(value: Any) -> Optional[dict[str, Any]]:
    """The video an idea was taken from ({"video", "title", "start", "end"}), or None for an idea the user typed."""
    if not isinstance(value, dict) or not isinstance(value.get("video"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{11}", value["video"]):
        return None
    num = lambda v: float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0  # noqa: E731
    return {"video": value["video"], "title": str(value.get("video_title") or ""), "start": num(value.get("start")), "end": num(value.get("end"))}


def source_url(j: dict[str, Any]) -> Optional[str]:
    """Where a job's source can be watched: its Short, or the video its idea was taken from at the place it starts."""
    if tiktok.is_id(j.get("video_id")):
        return tiktok.address(j["video_id"], j.get("channel") or "")
    if j.get("video_id"):
        return f"https://www.youtube.com/shorts/{j['video_id']}"
    v = idea_video(j.get("idea"))
    return f"https://www.youtube.com/watch?v={v['video']}&t={int(v['start'])}s" if v else None


def public_job(j: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": j["id"], "title": j["title"], "channel": j["channel"],
        # None = the channel has no usual-views figure (topic research on a channel with too few Shorts): the
        # interface then shows the views instead. A multiple is never made up.
        "multiple": None if j.get("no_median") else j["multiple"],
        "views": j.get("views"), "topic": j.get("topic"),  # the topic the user researched; None for a scan find
        "idea": bool(idea_text(j.get("idea"))),  # made from an idea, typed or taken from a longer video: there is no source Short
        # The video an idea was taken from, in words for the card ("Video title · 2:10 to 4:35"); None for a typed idea or a job with a source Short.
        "idea_from": (lambda v: f"{v['title'] or 'a video'} · {ideas.clock(v['start'])} to {ideas.clock(v['end'])}" if v else None)(idea_video(j.get("idea"))),
        "stage": j["stage"], "progress": round(float(j["progress"]), 1), "status": j["status"], "note": j["note"],
        "url": source_url(j),  # the source Short, or the video an idea was taken from; None when there is neither
        "source_seconds": j.get("source_seconds"),  # how long the source Short is; None when not known
        "published": j.get("published") or None,  # when the source Short was posted (ISO 8601, as YouTube gives it)
        # When the job's current video was rendered (ms since 1970), for the date on its card and the newest-first
        # order of the Review column; None while there is no video.
        "made": int((j.get("video") or {}).get("stamp") or 0) or None,
        # Shots about a game the Short compares its main game with, that show another game's footage because none of
        # the compared game could be used: the passage will not make sense until that is put right by hand.
        "compare_missing": sum(1 for s in j.get("shots") or [] if s.get("role") == "comparison" and (s.get("fallback") or s.get("missing"))) or None,
        # Clips of this Short that are not the verified original and still need finding and editing in by hand.
        "manual": {"clips": clips.manual_count([c for c in j.get("clips") or [] if c.get("used", True)])} if clips.manual_count([c for c in j.get("clips") or [] if c.get("used", True)]) else None,
        # Said in plain words when the script could not honestly reach the 70 s floor; None otherwise.
        "under_floor": (j.get("research") or {}).get("note") or None,
    }


class JobData:
    """What a worker may read and write about its own job. Every call re-checks the job still exists."""

    def __init__(self, engine: "Engine", job_id: int) -> None:
        self.e = engine
        self.id = job_id

    def _job(self) -> dict[str, Any]:
        if self.e._stopping:
            raise EngineStopping()
        j = self.e.store.job(self.id)
        if j is None:
            raise JobCancelled()
        return j

    def script(self) -> str:
        with self.e.cond:
            return self._job()["script"]

    def set_script(self, text: str) -> None:
        with self.e.cond:
            self._job()
            self.e.store.update_job(self.id, script=text)
            self.e._changed()

    def needs_writing(self) -> bool:
        """True when a model should write the script now: there is none, or a rewrite was asked for since the last one."""
        with self.e.cond:
            j = self._job()
            return not j["script"].strip() or j["variant"] > (j.get("written") or 0)

    def set_written_script(self, text: str, read: Optional[str] = None) -> bool:
        """Store a model-written draft and remember which rewrite request it answers.

        `read` is the editor's text as the worker read it before asking the model. If the text is different now, the
        user has typed while the model was writing: their text is kept, the draft is dropped and False is returned.
        The request still counts as answered, so the stage does not pay for another draft when it next runs.
        """
        with self.e.cond:
            j = self._job()
            kept = read is not None and j["script"] != read
            if kept:
                self.e.store.update_job(self.id, written=j["variant"])
            else:
                self.e.store.update_job(self.id, script=text, written=j["variant"])
            self.e._changed()
            return not kept

    def variant(self) -> int:
        with self.e.cond:
            return self._job()["variant"]

    def chunks(self) -> list[dict[str, Any]]:
        with self.e.cond:
            self._job()
            return self.e.store.chunks(self.id)

    def put_chunks(self, texts: list[str], clip_numbers: Optional[list[Optional[int]]] = None) -> None:
        with self.e.cond:
            self._job()
            self.e.store.replace_chunks(self.id, texts, clip_numbers)
            self.e._changed()

    # -- the quality round: source length, research, played clips ---------------------------------
    def published(self) -> str:
        """When the source Short was uploaded (ISO), or ""."""
        with self.e.cond:
            return self._job().get("published") or ""

    def channel(self) -> str:
        with self.e.cond:
            return self._job()["channel"]

    def set_source_seconds(self, seconds: Optional[float]) -> None:
        with self.e.cond:
            self._job()
            if seconds:
                self.e.store.update_job(self.id, source_seconds=float(seconds))
                self.e._changed()

    def research(self) -> Optional[dict[str, Any]]:
        with self.e.cond:
            return self._job()["research"]

    def set_research(self, rec: Optional[dict[str, Any]]) -> None:
        with self.e.cond:
            self._job()
            self.e.store.update_job(self.id, research=rec)
            self.e._changed()

    def clips(self) -> Optional[list[dict[str, Any]]]:
        with self.e.cond:
            return self._job()["clips"]

    def set_clips(self, records: Optional[list[dict[str, Any]]]) -> None:
        with self.e.cond:
            self._job()
            self.e.store.update_job(self.id, clips=records)
            self.e._changed()

    def set_script_plan(self, plan: Optional[dict[str, Any]]) -> None:
        with self.e.cond:
            self._job()
            self.e.store.update_job(self.id, script_plan=plan)
            self.e._changed()

    def clip_chunk(self, idx: int) -> dict[str, Any]:
        """Give a clip chunk its sound: the clip's own, cut from its file. Raises clips.ClipError in plain words."""
        with self.e.cond:
            self._job()
        return self.e.clip_take(self.id, idx)

    def update_chunk(self, idx: int, **fields: Any) -> None:
        with self.e.cond:
            self._job()
            self.e.store.update_chunk(self.id, idx, **fields)
            self.e._changed()

    def video_id(self) -> Optional[str]:
        """The source Short's YouTube id, or None for a job the scan did not find (sample jobs)."""
        with self.e.cond:
            return self._job().get("video_id")

    def idea(self) -> str:
        """The idea this job is made from, in the user's own words; "" for a job that has a source Short."""
        with self.e.cond:
            return idea_text(self._job().get("idea"))

    def idea_said(self) -> list[str]:
        """What the video this job's idea was taken from states as fact; [] for an idea the user typed."""
        with self.e.cond:
            rec = self._job().get("idea")
        return [x for x in (rec.get("said") if isinstance(rec, dict) and isinstance(rec.get("said"), list) else []) if isinstance(x, str)]

    def breakdown(self) -> Optional[dict[str, Any]]:
        with self.e.cond:
            return self._job()["breakdown"]

    def set_breakdown(self, b: dict[str, Any]) -> None:
        with self.e.cond:
            self._job()
            self.e.store.update_job(self.id, breakdown=b)
            self.e._changed()

    def add_cost(self, dollars: float) -> None:
        """Add to what this job has cost in paid model calls."""
        with self.e.cond:
            j = self._job()
            self.e.store.update_job(self.id, cost=round(float(j.get("cost") or 0.0) + max(0.0, float(dollars)), 6))
            self.e._changed()

    def voice_id(self) -> str:
        """The pace a script is written to (rewrite.voiced_by): the one the voice service names for itself ("eleven"),
        else the voice setting in force ("higgsfield", "local:V09")."""
        with self.e.cond:
            return getattr(self.e.voice_service, "pace", None) or self.e.voice

    def model(self, stage_key: str) -> str:
        """The model chosen for a thinking stage."""
        with self.e.cond:
            return self.e.models[stage_key]

    def master(self) -> Optional[dict[str, float]]:
        with self.e.cond:
            return self._job()["master"]

    def set_master(self, master: dict[str, float]) -> None:
        with self.e.cond:
            self._job()
            self.e.store.update_job(self.id, master=master)
            self.e._changed()

    def shots(self) -> list[dict[str, Any]]:
        with self.e.cond:
            return self._job()["shots"]

    def set_shots(self, shots: list[dict[str, Any]]) -> None:
        with self.e.cond:
            j = self._job()
            self.e.store.update_job(self.id, shots=self.e._with_clips(j, shots))  # SCRIPT side: a played clip's shots show the clip
            self.e._changed()

    def title(self) -> str:
        with self.e.cond:
            return self._job()["title"]

    def paths(self) -> dict[str, Path]:
        """Where this job's files live: the footage cache and library, its voice track, its render, the finished folder."""
        with self.e.cond:
            j = self._job()
            e = self.e
            voice_rel = (j["master"] or {}).get("file") or "missing"
            return {"cache": e.data_dir / "footage", "library": e.library_dir, "voice": e.data_dir / voice_rel,
                    "video": e.data_dir / "video" / f"job{self.id}" / "short.mp4", "finished": e.finished_dir}

    def own(self) -> dict[str, Any]:
        """How much of this Short shows the user's own footage: {"percent": None (automatic) or 0 to 100, "games": None
        (every indexed game) or the names chosen, "dir": where the indexes are}. The job's own choice (Start again) wins
        over the setting."""
        with self.e.cond:
            chosen = self._job().get("own")
            if isinstance(chosen, dict):
                return {"percent": chosen.get("percent"), "games": chosen.get("games"), "dir": self.e.own_dir}
            return {"percent": self.e.own_percent, "games": None, "dir": self.e.own_dir}

    def brief(self) -> dict[str, Any]:
        """What the user asked of this Short when it was started again: {"notes", "links"} (links.py). Empty when nothing."""
        with self.e.cond:
            return links.stored(self._job().get("brief"))

    def set_video(self, video: dict[str, Any], rendered: Optional[dict[str, Any]] = None, check: Optional[dict[str, Any]] = None) -> None:
        """Record the rendered Short, what it was rendered from (see Engine.render_job) and what the check of it
        found (Engine.check_render; None = not checked)."""
        with self.e.cond:
            self._job()
            self.e.store.update_job(self.id, video=video, rendered=rendered, qc=check)
            self.e._changed()

    def check(self, done: dict[str, Any], repair: bool = True) -> dict[str, Any]:
        """Check a render of this job's Short and repair what can be repaired, once (Engine.check_render). Gives
        back the render to keep, with what was found as "qc". Trouble of the check's own never raises."""
        with self.e.cond:
            self._job()
        return self.e.check_render(self.id, done, repair=repair)

    def popups(self) -> Optional[dict[str, Any]]:
        """Plan this job's pop-up pictures if that has not been done (Engine.plan_popups). Never fails the job."""
        with self.e.cond:
            self._job()
        return self.e.plan_popups(self.id)

    def render(self) -> dict[str, Any]:
        """Render this job's Short with its saved edit. Raises assemble.AssembleError in plain words."""
        with self.e.cond:
            self._job()
        return self.e.render_job(self.id)

    def set_footage(self, shots: list[dict[str, Any]], table: Optional[dict[str, Any]]) -> None:
        """Store the shots with their footage, and the table of the sources they were placed on (places.table)."""
        with self.e.cond:
            j = self._job()
            shots = self.e._with_clips(j, shots)  # SCRIPT side: whatever the footage search did, a played clip's shots show the clip
            self.e.store.update_job(self.id, shots=places.with_src(shots, table) if table else shots, sources=table)
            self.e._changed()

    def build_master(self) -> dict[str, Any]:
        """Build and store the finished voice track from this job's takes. Raises master.MasterError in plain words."""
        with self.e.cond:
            self._job()
        m = self.e.build_master(self.id)
        if m is None:
            raise JobCancelled()
        return m

    def voice_chunk(self, idx: int) -> dict[str, Any]:
        """Make sure a chunk has a real take: buy and store one, or use the one already there (credits 0).
        Raises voice.VoiceError in plain words; JobCancelled if the job went away."""
        with self.e.cond:
            self._job()
        r = self.e.voice_take(self.id, idx)
        if r is None:
            raise JobCancelled()
        return r

    def footage_channel_name(self) -> Optional[str]:
        """Name of an enabled footage-role channel (credited on third-party shots), if any."""
        with self.e.cond:
            for c in self.e.store.channels():
                if c["role"] == "footage" and c["enabled"]:
                    return c["name"]
            return None

    def take_fail_once(self) -> bool:
        """Demo hook: True exactly once for a job flagged to fail its footage stage a single time."""
        with self.e.cond:
            j = self._job()
            if j["fail_once"]:
                self.e.store.update_job(self.id, fail_once=False)
                return True
            return False


class StageContext:
    """The worker's handle on the engine. See the interface notes at the top of stages.py."""

    def __init__(self, engine: "Engine", job_id: int, stage: Stage) -> None:
        self.e = engine
        self.job_id = job_id
        self.stage = stage
        self.data = JobData(engine, job_id)

    def _check(self) -> None:
        if self.e._stopping:
            raise EngineStopping()
        st = self.e.store.job_state(self.job_id)
        if st is None or st != (self.stage.id, "working"):
            raise JobCancelled()

    def progress(self, pct: float) -> None:
        e = self.e
        with e.cond:
            self._check()
            e.store.update_job(self.job_id, progress=max(0.0, min(100.0, float(pct))))
            e._changed()
            while not e.running:  # paused: park here, still `working`
                e.cond.wait(0.5)
                self._check()

    def log(self, text: str) -> None:
        with self.e.cond:
            self._check()
            self.e.store.add_history(self.job_id, text)
            self.e._changed()

    def fail(self, note: str, retry: Optional[bool] = None, cause: Optional[BaseException] = None) -> None:
        """Stop the stage with a reason in plain words. `retry`: may trying again by itself help? Left out, the
        caught exception's own answer is used (`cause`, see errors.Failure), else yes."""
        raise StageFailed(note, bool(getattr(cause, "retry", True) if retry is None else retry), cause)

    def keep(self, what: str, value: Any = "") -> None:
        """Note a fact for the problem report, should this try fail."""
        trace.note("fact", what=what, value=value)

    @property
    def last_try(self) -> bool:
        """True when a failure of this try leaves the job stuck: no automatic retry comes after it."""
        with self.e.cond:
            j = self.e.store.job(self.job_id)
            return j is None or self.e._tries(j).get("failed", 0) + 1 >= self.e.max_tries

    def sleep(self, seconds: float) -> None:
        self.e.sleep(seconds)


class Engine:
    def __init__(self, data_dir: str | Path, *, speed: Optional[float] = None, demo: bool = False,
                 dev: bool = False, stages: Optional[list[Stage]] = None,
                 scanner: Optional[Scanner] = None, scan_interval: float = SCAN_INTERVAL, game_scanner: Optional[GameScanner] = None,
                 voice_service: Optional[Any] = None, topic_tools: Optional[topics.Tools] = None) -> None:
        if speed is None:
            try:
                speed = float(os.environ.get("ENGINE_SPEED", "") or 1.0)
            except ValueError:
                speed = 1.0
        self.speed = max(0.01, float(speed))
        self.dev = bool(dev)
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.stages: list[Stage] = list(stages) if stages is not None else list(STAGES)
        self.stage_by_id = {s.id: s for s in self.stages}

        self.store = Store(self.data_dir / "pipeline.db")
        self.cond = threading.Condition(self.store.lock)
        self.running = False  # never persisted: the engine always boots stopped
        # Goes up with every change and is sent as `seq`, so the page can drop an older answer that arrives after a
        # newer one. It starts from the clock (and from where the last run left off), so it never goes back across
        # a restart either.
        try:
            left_off = int(self.store.get_setting("seq") or 0)
        except ValueError:
            left_off = 0
        self.version = max(int(time.time() * 1000), left_off + 1)
        self._stopping = False
        self._stop_evt = threading.Event()
        self._started = False
        self.scanning_id: Optional[int] = None
        self._scan_restart = False
        self._scan_pos = 0         # row id of the last channel checked in the sweep under way; 0 between sweeps
        self._sweep_once = False   # "Scan now" was pressed: one sweep is owed, whether or not Start is on
        self._sweeps = 0
        self._next_sweep = 0.0  # time.monotonic() before which the scan rests
        self.scanner: Scanner = scanner or _real_scanner
        self.scan_interval = float(scan_interval)
        self._scan_errors: dict[int, str] = {}  # channel id -> why its last check failed (plain words)
        self.game_scanner: GameScanner = game_scanner or _real_game_scanner
        self._games_busy: set[int] = set()         # channels whose games are being scanned for the pop-up
        self._games_errors: dict[int, str] = {}    # channel id -> why that scan failed (plain words)
        self._fixed_voice = voice_service     # a stand-in handed in (tests): the voice setting never replaces it
        self._gpu_busy = False                # a local take or a render has the graphics card (see _gpu)
        self.topic_tools: topics.Tools = topic_tools or topics.Tools()
        # The topic search under way or last finished. Never persisted: a restart has no search under way.
        self._research: dict[str, Any] = {"busy": False, "topic": "", "text": "", "ok": None, "cost": 0.0, "failed": False}
        self.credits: Optional[float] = None  # the paid voice service's balance; None until the first successful look
        self._remastering: set[int] = set()   # jobs whose voice track is being rebuilt on a side thread
        self._saving: set[int] = set()        # jobs whose approved video is being copied to the finished folder
        self._rerendering: set[int] = set()   # jobs at Review being rendered again with the user's edits
        self._kitting: set[int] = set()       # jobs whose titles, description and covers are being made (publish.py)
        self.auto_kit = False                 # make them by itself when a Short is approved; the real app turns it on
        self.kit_asker: Callable[..., dict[str, Any]] = publish.ask   # the one paid request; tests pass their own
        self.plates: Any = publish.Plates()   # the paid cover picture (Higgsfield); tests pass their own
        self.open_plates: Any = publish.OpenPlates()   # the same picture through OpenRouter, for a PC with no Higgsfield tool
        self._rereading: set[int] = set()     # of those, the ones whose footage is being read again first (a Short made before the editor)
        self.sfx = sfx.Library(self.data_dir)  # the editor's sounds and music
        self._measuring = False               # the user's sound folder is being measured on a side thread
        self._frames = threading.BoundedSemaphore(FRAMES_AT_ONCE)
        self._frames_served = 0               # since the thumbnails folder was last tidied
        self._frames_tidying = False
        self.today_fn: Callable[[], str] = lambda: time.strftime("%Y-%m-%d")  # local date; tests replace it
        self.now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
        self._threads: list[threading.Thread] = []
        self._workers: dict[int, threading.Thread] = {}
        self._procs = procs.Group()  # every child process this engine starts (ffmpeg, yt-dlp, the Higgsfield tool)
        self._buying: set[tuple[int, int]] = set()  # (job, chunk) with a take being bought: never two at once
        self._new_text: dict[tuple[int, int], str] = {}  # (job, chunk): the words its regeneration says instead; kept only once the take is in
        self.purchase_grace = PURCHASE_GRACE
        self.max_tries = MAX_TRIES
        self.retry_waits: tuple[float, ...] = RETRY_WAITS  # divided by `speed`, like every other wait here
        self._countdown: tuple[int, ...] = ()               # the seconds last shown on the jobs waiting to retry
        self._log = report.log_ring()                       # the engine's last log lines, for problem reports
        self.qc_tools = qc.Tools()                          # what the check of a rendered video sees and asks with; tests put their own here
        self.popup_tools = popups.Tools()                   # what the pop-up pictures ask and fetch with; tests put their own here

        self._recover()
        # Off (the default): a picked Short runs from Script straight into Voice. On: it waits at Script for the user's OK.
        self.popups_on = self.store.get_setting("popups") != "0"   # pictures of the people and articles a Short talks about (popups.py)
        chosen = self.store.get_setting("approve_scripts")
        self.approve_scripts = chosen == "1"
        if chosen is None:  # a database from before the setting existed: its jobs waiting at Script are not left behind a gate that is now off
            with self.store.tx():
                self._open_script_gate()
                self.store.set_setting("approve_scripts", "0")
        if self.store.get_setting("seeded") is None:
            seed.seed(self.store, demo)
        p = self.store.get_setting("parallel")
        self.parallel = int(p) if p and p.isdigit() and 1 <= int(p) <= MAX_PARALLEL else DEFAULT_PARALLEL
        self.models = {k: self.store.get_setting("model_" + k) or d for k, d in DEFAULT_MODELS.items()}
        try:
            self.beat_pause = min(master.PAUSE_MAX, max(master.PAUSE_MIN, float(self.store.get_setting("beat_pause") or master.DEFAULT_PAUSE)))
        except ValueError:
            self.beat_pause = master.DEFAULT_PAUSE
        # Folders outside the data folder. Both default to inside it; POST /api/settings moves them.
        self.library_dir = Path(self.store.get_setting("library_dir") or self.data_dir / "library")
        self.finished_dir = Path(self.store.get_setting("finished_dir") or self.data_dir / "finished")
        self.reports_dir = Path(self.store.get_setting("reports_dir") or self.data_dir / "reports")  # problem reports (report.py)
        # The user's own recordings (own.py): where their indexes are, and how much of a Short shows them (None = automatic).
        self.own_dir = Path(self.store.get_setting("own_dir") or self.data_dir / "own-footage")
        try:
            self.own_percent: Optional[int] = own.percent_of(json.loads(self.store.get_setting("own_percent") or "null"))
        except ValueError:
            self.own_percent = None
        # The user's own sounds and music for the editor. Unset until chosen; nothing is ever written into them.
        self.sounds_dir: Optional[Path] = Path(v) if (v := self.store.get_setting("sounds_dir")) else None
        self.music_dir: Optional[Path] = Path(v) if (v := self.store.get_setting("music_dir")) else None
        try:
            self.credit_cap = min(voice.CAP_MAX, max(voice.CAP_MIN, float(self.store.get_setting("credit_cap") or voice.DEFAULT_DAILY_CAP)))
        except ValueError:
            self.credit_cap = voice.DEFAULT_DAILY_CAP
        # The voice (localvoice.py). The two paths default to where they are on the owner's PC, only when they are
        # there; a choice of voice that was never made is worked out at every start (see _default_voice), so a
        # database from before the local voice moves to it by itself and a PC without the model stays on Higgsfield.
        self.clones_dir = self._stored_path("clones_dir", localvoice.DEFAULT_CLONES_DIR, Path.is_dir)
        self.qwen_python = self._stored_path("qwen_python", localvoice.DEFAULT_QWEN_PYTHON, Path.is_file)
        self.whisper_python = self._stored_path("whisper_python", localvoice.DEFAULT_WHISPER_PYTHON, Path.is_file)
        self._clones = localvoice.clones_in(self.clones_dir)
        # The cloned voices: what was pasted in Settings, else the ones this copy of the app came with (house.py).
        mine = house.get()
        self.higgsfield_voice = self._stored_text("higgsfield_voice_id", mine["higgsfield_voice"]["id"])
        self.elevenlabs_voice = self._stored_text("elevenlabs_voice_id", mine["elevenlabs_voice"]["id"])
        self.elevenlabs_model = self._stored_text("elevenlabs_model", "") or mine["elevenlabs_voice"]["model"]
        self.voice = self.store.get_setting("voice") or self._default_voice()
        if voice_service is not None:
            self.voice = getattr(voice_service, "voice_id", "higgsfield")
        self._local: Optional[localvoice.LocalVoice] = None   # kept across a change of clone, so the model stays loaded
        self.voice_service: Any = voice_service or self._make_voice()
        self._roll_day_locked()
        self._purge_closed()

    # -- the day ----------------------------------------------------------------------------------
    def _roll_day_locked(self) -> None:
        """On the first look of a new local day: restart the finished-today count and drop candidates that have gone stale.

        Finished jobs stay on the board. A dropped candidate stays in `seen`,
        so the scan never offers it again.
        """
        today = self.today_fn()
        last = self.store.get_setting("slots_day")
        if last == today:
            return
        with self.store.tx():
            if last is not None:
                self.store.set_setting("finished_today", "[]")
                now = self.now_fn()
                for c in self.store.candidates_with_video():
                    age = scan.age_days(c["published"] or "", now)
                    # a Short found by topic research was allowed to be older to begin with
                    if age is not None and age > (topics.MAX_AGE_DAYS if c["topic"] else scan.MAX_AGE_DAYS):
                        self.store.delete_job(c["id"])
            self.store.set_setting("slots_day", today)
        self.version += 1

    # -- lifecycle --------------------------------------------------------------------------------
    def _recover(self) -> None:
        """After a crash or a stop: working jobs go back to queued, generating chunks go back to pending.

        A chunk caught mid-regeneration on a job already past Voice goes back to the take it had (pending when that
        take's file is gone) with a note. It is never bought again here: Start is off and nobody asked.
        """
        with self.store.tx():
            for j in self.store.jobs_brief():
                if j["status"] == "working" and j["stage"] == 7 and (self.store.job(j["id"]) or {}).get("video"):
                    # It was being rendered again with the user's edits. The video it had is only replaced by a
                    # finished render, so it is still whole: the job goes back to Review with it.
                    self.store.update_job(j["id"], stage=8, status="waiting", progress=100)
                    self.store.add_history(j["id"], "Engine restarted while the video was being rendered again. The earlier video is kept")
                elif j["status"] == "working":
                    self.store.update_job(j["id"], status="queued", progress=0)
                    self.store.add_history(j["id"], "Engine restarted, job put back in the queue")
            for c in self.store.generating_chunks_past_voice(3):
                # a pretend take (sample job) has no file; a real one must still be on disk to count
                usable = c["take"] > 0 and (not c["file"] or (self.data_dir / c["file"]).is_file())
                self.store.update_chunk(c["job_id"], c["idx"], status="ready" if usable else "pending", progress=100 if usable else 0,
                                        note=REGEN_INTERRUPTED)
            self.store.reset_generating_chunks()

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        for target, name in ((self._dispatch_loop, "dispatcher"), (self._scan_loop, "scan")):
            t = threading.Thread(target=target, name=name, daemon=True)
            self._threads.append(t)
            t.start()
        with self.cond:
            self._tidy_frames()   # the editor's thumbnails: a cache that would otherwise only ever grow
        self.refresh_credits()

    def stop(self) -> None:
        with self.cond:
            if self._stopping:
                return
            self._stopping = True
            self._stop_evt.set()
            self.cond.notify_all()
            threads = list(self._threads) + list(self._workers.values())
        self._procs.stop()   # ffmpeg, yt-dlp and the rest end now, so nothing keeps writing after the engine has gone
        with self.cond:      # a take being bought is paid for already: wait for it so it is recorded, not lost
            wait_until = time.monotonic() + self.purchase_grace
            while self._buying and time.monotonic() < wait_until:
                self.cond.wait(0.1)
        self._procs.close()
        if self._local is not None:
            self._local.stop(wait=False)  # its workers were ended just now with every other child
        deadline = time.monotonic() + 1.5
        for t in threads:
            if t is not threading.current_thread():
                t.join(max(0.0, deadline - time.monotonic()))
        try:
            self.store.set_setting("seq", str(self.version))
        except Exception:  # the clock alone still keeps `seq` rising
            pass
        self.store.close()

    # -- voice spend ------------------------------------------------------------------------------
    def _spent_today_locked(self) -> float:
        if self.store.get_setting("voice_day") != self.today_fn():
            return 0.0
        try:
            return float(self.store.get_setting("voice_spent") or 0.0)
        except ValueError:
            return 0.0

    def _reserve_credits(self, price: float) -> None:
        """Count a purchase against today's cap, or refuse it. Called right before each take is bought."""
        with self.cond:
            if self._stopping:
                raise voice.VoiceError("The engine is shutting down, so nothing new was bought.")
            spent = self._spent_today_locked()
            if spent + price > self.credit_cap + 1e-9:
                raise voice.VoiceError(f"Today's voice budget is used up: {spent:g} of {self.credit_cap:g} credits spent and this take costs {price:g}. "
                                       "Raise the cap in the top bar, or carry on tomorrow.", retry=False)
            with self.store.tx():
                self.store.set_setting("voice_day", self.today_fn())
                self.store.set_setting("voice_spent", repr(round(spent + price, 3)))
            self._changed()

    def _cover_spent_locked(self) -> float:
        if self.store.get_setting("cover_day") != self.today_fn():
            return 0.0
        try:
            return float(self.store.get_setting("cover_spent") or 0.0)
        except ValueError:
            return 0.0

    def _reserve_cover(self, price: float) -> None:
        """Note a cover picture in today's cover spend. Nothing caps it: a cover is made because the user asked for
        one (Richard, 2026-12-05)."""
        with self.cond:
            if self._stopping:
                raise publish.PublishError("The engine is shutting down, so nothing new was bought.")
            spent = self._cover_spent_locked()
            with self.store.tx():
                self.store.set_setting("cover_day", self.today_fn())
                self.store.set_setting("cover_spent", repr(round(spent + price, 3)))

    def _cover_plates(self) -> Any:
        """Who makes the cover picture: Higgsfield when its tool is on this PC, otherwise OpenRouter (the key every
        owner already has). Asked each time, so installing the tool later is enough to switch."""
        if type(self.plates) is publish.Plates:
            try:
                voice.find_program()
            except voice.VoiceError:
                return self.open_plates
        return self.plates

    def _reserve_cover_dollars(self, _price: float) -> None:
        """A cover picture paid in dollars: it is counted in the job's cost, not in the day's Higgsfield credits."""
        if self._stopping:
            raise publish.PublishError("The engine is shutting down, so nothing new was bought.")

    def _reserve_nothing(self, _price: float) -> None:
        """A free take: nothing to count, but nothing new is started once the engine is stopping."""
        if self._stopping:
            raise EngineStopping()

    @contextmanager
    def _gpu(self) -> Iterator[None]:
        """The graphics card, for one heavy job at a time: a local voice take or a render. The lanes already keep the
        Voice and Assemble stages apart (see _lane); this also covers what runs outside them (Regenerate, Render
        again), and it is what makes two local takes impossible at once."""
        with self.cond:
            while self._gpu_busy and not self._stopping:
                self.cond.wait(0.5)
            if self._stopping:
                raise EngineStopping()
            self._gpu_busy = True
        try:
            yield
        finally:
            with self.cond:
                self._gpu_busy = False
                self.cond.notify_all()

    def set_credit_cap(self, cap: Any) -> None:
        if isinstance(cap, bool) or not isinstance(cap, (int, float)) or not voice.CAP_MIN <= cap <= voice.CAP_MAX:
            raise ApiError(400, f"The daily voice cap must be from {voice.CAP_MIN:g} to {voice.CAP_MAX:g} credits.")
        with self.cond:
            self.store.set_setting("credit_cap", repr(float(cap)))
            self.credit_cap = float(cap)
            self._changed()

    def refresh_credits(self) -> None:
        """Look up the paid voice service's balance on a side thread; the top bar shows it when it arrives."""
        def look() -> None:
            try:
                with self._procs.owner():
                    value = self.voice_service.balance()
            except EngineStopping:
                return
            except voice.VoiceError as e:
                log.warning("could not read the voice service's balance: %s", e)
                value = None
            except Exception:
                log.exception("could not read the voice service's balance")
                value = None
            try:
                with self.cond:
                    if not self._stopping and value != self.credits:
                        self.credits = value
                        self._changed()
            except EngineStopping:
                pass

        if self._stopping:
            return
        if not getattr(self.voice_service, "paid", True):  # the local voice: there is no balance to look up or show
            with self.cond:
                if self.credits is not None:
                    self.credits = None
                    self._changed()
            return
        self._threads = [t for t in self._threads if t.is_alive()]
        t = threading.Thread(target=look, name="credits", daemon=True)
        self._threads.append(t)
        t.start()

    def _audio_dir(self, job_id: int) -> Path:
        return self.data_dir / "audio" / f"job{job_id}"

    def voice_take(self, job_id: int, idx: int, *, regen: bool = False) -> Optional[dict[str, Any]]:
        """Give a chunk a real take and record it. None if the job or chunk has gone. Raises voice.VoiceError.

        This is the one place takes are bought, and one chunk of one job is only ever bought by one caller at a
        time (`_buying`). A second caller waits for the first. The Voice worker (`regen` false) then uses the
        finished take it finds, with credits 0, instead of buying another; so does a worker that arrives after a
        regeneration ended. A regeneration (`regen` true) was given the chunk's slot by `_do_regen_chunk` and
        always buys.
        """
        key = (job_id, idx)
        with self.cond:
            while not regen and key in self._buying:
                if self._stopping:
                    raise EngineStopping()
                self.cond.wait(0.5)
            if self._stopping:
                raise EngineStopping()
            c = self.store.chunk(job_id, idx)
            if c is None:
                return None
            file = self.store.chunk_file(job_id, idx)
            if not regen:
                if c["status"] == "ready" and file:  # voiced meanwhile, by the regeneration this caller waited for
                    return {"credits": 0.0, "seconds": c["seconds"], "note": "", "file": file, "trimmed": c["trimmed"], "take": c["take"]}
                self._buying.add(key)
                self.store.update_chunk(job_id, idx, status="generating", progress=30)
                self._changed()
            resume = self.store.chunk_pending_url(job_id, idx)
            words = self._new_text.get(key) if regen else None
            if words:   # the clip was given new words in the editor: a take of the old ones waiting somewhere is not it
                c, resume = dict(c, text=words), None
        try:
            return self._buy_take(job_id, idx, c, resume)
        finally:
            if not regen:
                self._release_chunk(key)
            if not self.store.closed:
                self._tidy_removed(job_id)  # audio that landed after the job was removed

    def _release_chunk(self, key: tuple[int, int]) -> None:
        with self.cond:
            self._buying.discard(key)
            self.cond.notify_all()

    def _buy_take(self, job_id: int, idx: int, c: dict[str, Any], resume: Optional[str]) -> Optional[dict[str, Any]]:
        with self.cond:   # a number no take of this chunk has had, the ones that were gone back from included
            number = max([c["take"]] + [int(t["take"]) for t in self.store.chunk_takes(job_id, idx)]) + 1
        service = self.voice_service  # the voice chosen now: a job's later takes follow a change of the setting
        paid = getattr(service, "paid", True)
        rel = Path("audio") / f"job{job_id}" / f"chunk{idx + 1:02d}_take{number}{getattr(service, 'ext', '.mp3')}"
        try:
            # Paid: a stop or a removed job leaves the tool alone, the take is being paid for. Free and local: it is
            # ended like any other work, nothing counts against the day's cap, and it waits its turn for the card.
            with (self._procs.purchase() if paid else nullcontext()), (self._gpu() if getattr(service, "uses_gpu", False) else nullcontext()):
                r = voice.take(service, c["text"], self.data_dir / rel, self._reserve_credits if paid else self._reserve_nothing,
                               resume_url=resume if paid else None)
        except voice.TakeNotDownloaded as e:
            # Paid for, not arrived: count what it cost now and keep its address, so the next attempt fetches it
            # instead of buying the chunk again.
            with self.cond:
                j = self.store.job(job_id)
                if j is not None:
                    with self.store.tx():
                        self.store.update_chunk(job_id, idx, pending_url=e.url)
                        self.store.update_job(job_id, credits=round(float(j.get("credits") or 0.0) + e.credits, 3))
                    self._changed()
            raise
        finally:
            self.refresh_credits()
        with self.cond:
            j = self.store.job(job_id)
            if j is None:
                return None
            with self.store.tx():
                used = rel.with_name(r["file"].name)  # the trimmed copy when the opening blip was cut, else the original
                had = self.store.chunk_row(job_id, idx) or {}
                was = had.get("text")
                # The take it replaces is kept (the last KEPT_TAKES of them), so it can be gone back to for nothing.
                earlier = self.store.chunk_takes(job_id, idx) + ([had] if had.get("file") and had.get("take") else [])
                for gone in earlier[:-KEPT_TAKES]:
                    old_file = self._data_file(str(gone.get("file") or ""))
                    if old_file:
                        old_file.unlink(missing_ok=True)
                ok = self.store.update_chunk(job_id, idx, status="ready", progress=100, take=number, seconds=r["seconds"], text=c["text"],
                                             note=r["note"], file=used.as_posix(), trimmed=r["trimmed"], pending_url=None, voice=service.label,
                                             takes=json.dumps(earlier[-KEPT_TAKES:]))
                if ok and was is not None and was != c["text"]:
                    # New words (the editor's Voice tab): the script follows where the old words can be found in it.
                    if (j["script"] or "").count(was) == 1:
                        self.store.update_job(job_id, script=j["script"].replace(was, c["text"]))
                    self.store.add_history(job_id, f"Clip {idx + 1} now says: {c['text'][:200]}")
                self.store.update_job(job_id, credits=round(float(j.get("credits") or 0.0) + r["credits"], 3))
            self._changed()
        return dict(r, take=number, file=used.as_posix()) if ok else None

    # -- the finished voice track -----------------------------------------------------------------
    def set_beat_pause(self, seconds: Any) -> None:
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not master.PAUSE_MIN <= seconds <= master.PAUSE_MAX:
            raise ApiError(400, f"The pause between beats must be from {master.PAUSE_MIN:g} to {master.PAUSE_MAX:g} seconds.")
        with self.cond:
            self.store.set_setting("beat_pause", repr(float(seconds)))
            self.beat_pause = float(seconds)
            self._changed()

    def build_master(self, job_id: int) -> Optional[dict[str, Any]]:
        """Build the finished voice track from the job's current takes and store it. None if the job has gone."""
        with self.cond:
            chunks = self.store.chunks(job_id)
            files = [self.store.chunk_file(job_id, c["index"]) for c in chunks]
            pause = self.beat_pause
        if not chunks:
            raise master.MasterError("There are no voice takes to build a track from.")
        for c, f in zip(chunks, files):
            if c["status"] != "ready" or not f:
                raise master.MasterError(f"Chunk {c['index'] + 1} has no finished take yet.")
        rel = Path("audio") / f"job{job_id}" / "master.wav"
        built = master.build([self.data_dir / f for f in files], self.data_dir / rel, pause,  # type: ignore[operator]
                             clips={i for i, c in enumerate(chunks) if c.get("clip")})
        spans = built.pop("spans")
        m = dict(built, file=rel.as_posix(), takes=[c["take"] for c in chunks],
                 chunks=[{"index": c["index"], "start": s["start"], "end": s["end"]} for c, s in zip(chunks, spans)])
        with self.cond:
            if not self.store.update_job(job_id, master=m):
                return None
            self._changed()
        return m

    # -- played clips (clips.py) --------------------------------------------------------------------
    def clip_take(self, job_id: int, idx: int) -> dict[str, Any]:
        """A clip chunk's "take": the clip's own sound, cut from its file into the job's audio folder. Costs nothing.
        Raises clips.ClipError in plain words, JobCancelled when the job or chunk has gone."""
        with self.cond:
            j = self.store.job(job_id)
            c = self.store.chunk(job_id, idx)
            if j is None or c is None:
                raise JobCancelled()
        rec = next((r for r in j["clips"] or [] if r["n"] == c.get("clip") and r.get("file")), None)
        if rec is None:
            raise clips.ClipError(f"The script plays clip {c.get('clip')}, but this job has no such clip. Take that block out of the script, or press Rewrite.", retry=False)
        if not Path(rec["file"]).is_file():
            raise clips.ClipError(f"The file of clip {rec['n']} is no longer on this PC ({rec['file']}). Press Rewrite to fetch it again.", retry=False)
        rel = Path("audio") / f"job{job_id}" / f"clip{rec['n']:02d}.wav"
        clips.cut_sound(Path(rec["file"]), float(rec["at"]), float(rec["seconds"]), self.data_dir / rel)
        with self.cond:
            if not self.store.update_chunk(job_id, idx, status="ready", progress=100, take=1, seconds=round(float(rec["seconds"]), 2), file=rel.as_posix(), note=""):
                raise JobCancelled()
            self._changed()
        return {"credits": 0.0, "seconds": rec["seconds"], "note": ""}

    def _with_clips(self, j: dict[str, Any], shots: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The shot plan with each played clip's own picture on the shots that cover it (clips.mark_shots). Call
        with the lock held. A job with no clip gets its shots back untouched."""
        records = {r["n"]: r for r in j.get("clips") or []}
        if not records or not shots:
            return shots
        by_chunk = {c["index"]: records[c["clip"]] for c in self.store.chunks(j["id"]) if c.get("clip") in records}
        spans = {c["index"]: c for c in (j["master"] or {}).get("chunks") or []}
        return clips.mark_shots(shots, spans, by_chunk) if by_chunk else shots

    def _clips_view(self, j: dict[str, Any], chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The clips this Short plays, for the job panel: when each plays in the finished video (once the voice track
        exists; until then where it is in the source Short, `in_video` false), who speaks, the words, where it came from."""
        spans = {c["index"]: c for c in (j["master"] or {}).get("chunks") or []}
        placed = {c["clip"]: spans[c["index"]] for c in chunks if c.get("clip") and c["index"] in spans}
        out = []
        for r in j.get("clips") or []:
            if not r.get("used", True):
                continue
            at = placed.get(r["n"])
            out.append({"start": round(float((at or r)["start"]), 2), "end": round(float((at or r)["end"]), 2), "in_video": at is not None,
                        "who": r.get("who") or "", "said": r.get("said") or "", "from": r["from"], "found_url": r.get("found_url")})
        return out

    def _research_view(self, j: dict[str, Any]) -> Optional[dict[str, Any]]:
        r = j.get("research")
        if not r:
            return None
        return {"added_seconds": float(r.get("added_seconds") or 0.0), "cost": round(float(r.get("cost") or 0.0), 4), "note": r.get("note") or "",
                "facts": [{"text": f["text"], "source_title": f["source_title"], "source_url": f["source_url"], "source_date": f.get("source_date")} for f in r.get("facts") or []]}

    def set_own_percent(self, value: Any) -> None:
        """How much of a Short shows the user's own footage, where a game is indexed: "auto" or 0 to 100."""
        try:
            percent = own.percent_of(value)
        except ValueError as e:
            raise ApiError(400, str(e)) from None
        with self.cond:
            self.store.set_setting("own_percent", json.dumps(percent))
            self.own_percent = percent
            self._changed()

    def set_folders(self, library: Any = None, finished: Any = None, sounds: Any = None, music: Any = None, reports: Any = None, own_dir: Any = None) -> None:
        """Move the footage library, the finished-videos folder and/or the problem-reports folder (each a full path,
        created if missing), and choose the editor's sounds and music folders (each a full path to a folder that is
        there, or "" for none: the app reads those two and never writes into them)."""
        chosen: list[tuple[str, Optional[Path]]] = []
        for key, value in (("library_dir", library), ("finished_dir", finished), ("sounds_dir", sounds), ("music_dir", music), ("reports_dir", reports), ("own_dir", own_dir)):
            if value is None:
                continue
            reads = key in ("sounds_dir", "music_dir")
            if reads and value == "":
                chosen.append((key, None))
                continue
            if not isinstance(value, str) or not value.strip() or not Path(value.strip()).is_absolute():
                raise ApiError(400, "A folder must be given as a full path.")
            chosen.append((key, Path(value.strip())))
        for key, p in chosen:  # before the lock is taken: the drive may be slow or asleep
            if p is None:
                continue
            if key in ("sounds_dir", "music_dir", "own_dir"):  # folders the user keeps: they must be there already
                if not p.is_dir():
                    raise ApiError(400, f"That folder does not exist: {p}")
                continue
            try:
                p.mkdir(parents=True, exist_ok=True)
            except OSError:
                raise ApiError(400, f"That folder could not be created: {p}")
        with self.cond:
            with self.store.tx():
                for key, p in chosen:
                    self.store.set_setting(key, str(p) if p else "")
                    setattr(self, key, p)
            self._changed()

    # -- which voice -------------------------------------------------------------------------------
    def _stored_path(self, key: str, default: str, there: Callable[[Path], bool]) -> Optional[Path]:
        """A path setting: what was stored ("" = none), else the default when it is on this PC, else none."""
        v = self.store.get_setting(key)
        if v is not None:
            return Path(v) if v else None
        return Path(default) if default and there(Path(default)) else None

    def _stored_text(self, key: str, default: str) -> str:
        v = self.store.get_setting(key)
        return (v if v is not None else default).strip()

    def _default_voice(self) -> str:
        """The Higgsfield voice, or the ElevenLabs one when that is the only cloned voice there is. The local clones
        were the default for one version (0.15.0): the owner found them robotic across a full script, so they are a
        choice in Settings and never picked for him."""
        return self._paid_default(self.higgsfield_voice, self.elevenlabs_voice)

    @staticmethod
    def _paid_default(higgsfield_voice: str, elevenlabs_voice: str) -> str:
        return "elevenlabs" if elevenlabs_voice and not higgsfield_voice else "higgsfield"

    @staticmethod
    def _can_speak(voice_id: str, clones: Optional[Path], python: Optional[Path]) -> bool:
        return bool(clones and python and python.is_file() and localvoice.prompt_file(clones, voice_id).is_file())

    def _make_voice(self) -> Any:
        """The service for the voice setting. Building it starts nothing: the local worker starts with its first take."""
        if self._fixed_voice is not None:
            return self._fixed_voice
        if self.voice == "elevenlabs":
            return voice.ElevenLabs(self.elevenlabs_voice, self.elevenlabs_model)
        if not self.voice.startswith("local:"):
            return voice.Higgsfield(self.higgsfield_voice)
        paths = (str(self.qwen_python or ""), str(self.whisper_python or ""))
        if self._local is None or self._local.pythons != paths:
            old, self._local = self._local, localvoice.LocalVoice(*paths)
            if old is not None:
                threading.Thread(target=old.stop, name="voice-stop", daemon=True).start()  # it may be mid-take: never waited for here
        self._local.use(self.voice.split(":", 1)[1], localvoice.prompt_file(self.clones_dir or Path(""), self.voice))
        return self._local

    def _voice_view(self) -> dict[str, Any]:
        """`voice` in the state: the choice, what it is called, whether it is the free local one, and what can be chosen."""
        marks: dict[str, str] = {}
        choices = [{"id": f"local:{n}", "name": f"Local clone {n}{marks.get(n, '')} · free, made on this PC"} for n in self._clones]
        if self.voice.startswith("local:") and self.voice not in {c["id"] for c in choices}:
            choices.append({"id": self.voice, "name": f"Local clone {self.voice[6:]} · its voice file is missing"})
        named = house.get()["higgsfield_voice"]
        who = named["name"] if named["name"] and named["id"] == self.higgsfield_voice else "Your cloned voice"
        choices.append({"id": "higgsfield", "name": f"{who} on Eleven v4 Turbo, through Higgsfield (uses Higgsfield credits)"})
        choices.append({"id": "elevenlabs", "name": "Your cloned voice, straight from ElevenLabs (uses your ElevenLabs characters)"})
        return {"id": self.voice, "label": self.voice_service.label, "local": not getattr(self.voice_service, "paid", True), "choices": choices,
                "unit": getattr(self.voice_service, "unit", "Higgsfield credits"),
                "higgsfield_voice_id": self.higgsfield_voice, "elevenlabs_voice_id": self.elevenlabs_voice, "elevenlabs_model": self.elevenlabs_model,
                "clones_dir": str(self.clones_dir or ""), "qwen_python": str(self.qwen_python or ""), "whisper_python": str(self.whisper_python or "")}

    def _voice_line(self, j: dict[str, Any]) -> str:
        """The job panel's line about the voice: the one new takes are made with, and whose the takes it has are."""
        now = self.voice_service.label
        made = {c["voice"] for c in self.store.chunks(j["id"]) if c.get("voice") and not c.get("clip")}
        others = sorted(made - {now})
        return now + (". New takes and Regenerate use this voice, chosen in Settings; takes already made keep theirs"
                      + (f" (some here were made by {', '.join(others)})" if others else "") if j["stage"] >= VOICE_STAGE else "")

    def set_voice(self, choice: Any = None, clones_dir: Any = None, qwen_python: Any = None, whisper_python: Any = None,
                  higgsfield_voice_id: Any = None, elevenlabs_voice_id: Any = None, elevenlabs_model: Any = None) -> None:
        """Choose the voice ("higgsfield", "elevenlabs" or "local:<name of a V*.pt>"), which cloned voice each paid
        service reads in (its voice ID there; "" for none) and the ElevenLabs model, and/or where the local voice's
        files are: the folder of voice files, its environment's python, and the python that has faster-whisper for the
        word check (each a full path that is there, or "" for none). Takes already made are not made again."""
        ids: dict[str, str] = {"higgsfield_voice": self.higgsfield_voice, "elevenlabs_voice": self.elevenlabs_voice, "elevenlabs_model": self.elevenlabs_model}
        for key, value, what in (("higgsfield_voice", higgsfield_voice_id, "Higgsfield voice ID"), ("elevenlabs_voice", elevenlabs_voice_id, "ElevenLabs voice ID"),
                                 ("elevenlabs_model", elevenlabs_model, "ElevenLabs model")):
            if value is None:
                continue
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.\-]{0,80}", value.strip()):
                raise ApiError(400, f"The {what} is letters, digits and dashes only, as the service shows it. Paste just the ID.")
            ids[key] = value.strip()
        ids["elevenlabs_model"] = ids["elevenlabs_model"] or house.get()["elevenlabs_voice"]["model"]
        paths: dict[str, Optional[Path]] = {"clones_dir": self.clones_dir, "qwen_python": self.qwen_python, "whisper_python": self.whisper_python}
        for key, value, what in (("clones_dir", clones_dir, "folder"), ("qwen_python", qwen_python, "file"), ("whisper_python", whisper_python, "file")):
            if value is None:
                continue
            if not isinstance(value, str) or (value.strip() and not Path(value.strip()).is_absolute()):
                raise ApiError(400, f"A {what} must be given as a full path.")
            p = Path(value.strip()) if value.strip() else None
            if p is not None and not (p.is_dir() if what == "folder" else p.is_file()):  # before the lock is taken: the drive may be slow
                raise ApiError(400, f"That {what} does not exist: {p}")
            paths[key] = p
        # No choice made now or ever: the default is worked out again, for the paths as they will be.
        chosen = choice if choice is not None else self.store.get_setting("voice") or (
            localvoice.DEFAULT_VOICE if self._can_speak(localvoice.DEFAULT_VOICE, paths["clones_dir"], paths["qwen_python"])
            else self._paid_default(ids["higgsfield_voice"], ids["elevenlabs_voice"]))
        if not isinstance(chosen, str) or not (chosen in ("higgsfield", "elevenlabs") or localvoice.VOICE_ID.fullmatch(chosen)):
            raise ApiError(400, "The voice must be higgsfield, elevenlabs or a local clone such as local:V09.")
        found = localvoice.clones_in(paths["clones_dir"])
        if chosen.startswith("local:"):
            name = chosen.split(":", 1)[1]
            if paths["qwen_python"] is None:
                raise ApiError(400, "The local voice needs the python of its own environment. Give its path first, or choose the Higgsfield voice.")
            if name not in found:
                raise ApiError(400, f"There is no {name}.pt in {paths['clones_dir'] or 'the voice files folder (none is set)'}. Choose that folder first, or another voice.")
        with self.cond:
            with self.store.tx():
                for key, p in paths.items():
                    if getattr(self, key) != p:
                        self.store.set_setting(key, str(p) if p else "")
                        setattr(self, key, p)
                for key, attr in (("higgsfield_voice_id", "higgsfield_voice"), ("elevenlabs_voice_id", "elevenlabs_voice"), ("elevenlabs_model", "elevenlabs_model")):
                    if getattr(self, attr) != ids[attr]:
                        self.store.set_setting(key, ids[attr])
                        setattr(self, attr, ids[attr])
                if choice is not None:
                    self.store.set_setting("voice", chosen)  # only a choice the user made is kept: see _default_voice
                self.voice, self._clones = chosen, found
                self.voice_service = self._make_voice()
            self._changed()
        self.refresh_credits()

    def _finished_today(self) -> list[int]:
        return json.loads(self.store.get_setting("finished_today") or "[]")

    def _finished_target(self, j: dict[str, Any]) -> Path:
        """Where an approved Short is saved: a folder of the finished folder named for the local day its video was
        last rendered, as month.day.year ("12.07.26"). A video with no render time on it goes under today. The file is
        named for the Short's title alone; when that day already has a video of that name (the same Short made again),
        this one is " (2)", " (3)" and so on, so nothing saved is ever written over."""
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", j["title"]).strip(" .")[:80] or "Short"
        stamp = int((j.get("video") or {}).get("stamp") or 0)
        year, month, date = self.today_fn().split("-")
        day = time.strftime("%m.%d.%y", time.localtime(stamp / 1000)) if stamp else f"{month}.{date}.{year[2:]}"
        target, n = self.finished_dir / day / f"{name}.mp4", 1
        while target.exists():
            n += 1
            target = target.with_name(f"{name} ({n}).mp4")
        return target

    @staticmethod
    def _copy_finished(src: Path, target: Path) -> None:
        """Copy a video to the finished folder. Called WITHOUT the lock: it is tens of MB onto a drive that may be
        slow. It is written beside its final name and renamed when complete, so a copy cut short is never left
        looking like a finished video."""
        part = target.with_name(target.name + ".part")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, part)
            os.replace(part, target)
        except OSError:
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            raise ApiError(409, f"The video could not be saved to {target.parent}. Check that the folder is there and the drive has room, then approve again.") from None

    def _approve_saved(self, j: dict[str, Any], target: Path) -> None:
        """Approve a rendered Short at Review: save the file with the lock released, then mark the job done.

        The caller has put the job in `_saving`, so nothing else can act on it meanwhile. Returns once the file is
        saved; raises ApiError(409) in plain words when it could not be, leaving the job waiting at Review. A
        rendered file that has gone missing cannot be approved: the job is queued at Assemble to render it again.
        """
        job_id, video = j["id"], j["video"]
        src = self.data_dir / video["file"]
        try:
            lost = not src.is_file()
            if not lost:
                self._copy_finished(src, target)
        except BaseException:
            with self.cond:
                self._saving.discard(job_id)
                self._changed()
            raise
        with self.cond:
            self._saving.discard(job_id)
            try:
                with self.store.tx():
                    if lost:
                        self.store.update_job(job_id, stage=7, status="queued", progress=0, note="", video=None, rendered=None, tries=None)
                        self.store.add_history(job_id, "The rendered video was missing, so it will be rendered again")
                    else:
                        self.store.update_job(job_id, video={**video, "saved": str(target)}, note="")
                        self._finish(job_id, f"Approved. Saved to {target}")
            finally:
                self._changed()
            again = "is being rendered again." if self.running else "is queued to be rendered again. Press Start to run it."
        if lost:
            raise ApiError(409, f"The rendered video was missing, so it {again}")

    # -- titles, description, hashtags and covers (publish.py) --------------------------------------
    def _do_kit(self, j: dict[str, Any], _chunk: Any) -> Callable[[], None]:
        """Make (or make again) what the Short needs to be posted. Costs one cheap model call and one generated
        cover picture (Higgsfield credits). Allowed once there is a video: at Review, and after approval."""
        if not j["breakdown"]:
            raise ApiError(409, "This is a sample job. It has no real video to write titles for.")
        if j["stage"] < 8 or not j["video"]:
            raise ApiError(409, "Titles and covers are made once the Short is rendered.")
        if j["id"] in self._kitting:
            raise ApiError(409, "They are being made right now.")
        self._kitting.add(j["id"])
        asked, self._kit_asked = getattr(self, "_kit_asked", None), None
        if asked is not None:   # what the user wrote beside Make again; kept with the kit, so the next one starts from it
            self.store.update_job(j["id"], publish=dict(j.get("publish") or {}, direction=asked))
        return lambda: self._spawn_kit(j["id"])

    def _kit_on_approval(self, job_id: int) -> None:
        """A Short was just approved. Titles and covers made while it was at Review are copied beside the saved
        video; when there are none yet they are made now (only when `auto_kit` is on). Never fails the approval."""
        with self.cond:
            j = self.store.job(job_id)
            kit = (j or {}).get("publish") or {}
            if j is not None and kit.get("made") and job_id not in self._kitting:
                where = self._save_kit_copies(j, kit)
                if where:
                    with self.store.tx():
                        self.store.update_job(job_id, publish=dict(kit, saved=where))
                    self._changed()
                return
        if self.auto_kit:
            try:
                self._start_kit(job_id)
            except ApiError:
                pass  # the Short is saved either way; the panel has a button to make them

    def _start_kit(self, job_id: int) -> None:
        with self.cond:
            after = self._do_kit(self._require_job(job_id), None)
            self._changed()
        after()

    def _spawn_kit(self, job_id: int) -> None:
        t = threading.Thread(target=self._kit_worker, args=(job_id,), name=f"kit-{job_id}", daemon=True)
        self._threads = [x for x in self._threads if x.is_alive()] + [t]
        t.start()

    def _kit_dir(self, job_id: int) -> Path:
        return self.data_dir / "publish" / f"job{job_id}"

    def _kit_worker(self, job_id: int) -> None:
        kit: Optional[dict[str, Any]] = None
        why = ""
        try:
            with self.cond:
                j = self._require_job(job_id)
                model = self.models["script"]
            direction = str((j.get("publish") or {}).get("direction") or "")
            got = self.kit_asker(j["title"], j["script"], games.line((j["breakdown"] or {}).get("games")), j["shots"], model, **({"direction": direction} if direction else {}))
            folder = self._kit_dir(job_id)
            covers = []
            credits = 0.0
            plates = self._cover_plates()
            dollars = bool(getattr(plates, "dollars", False))   # OpenRouter is paid in dollars, Higgsfield in credits
            reserve = self._reserve_cover_dollars if dollars else self._reserve_cover
            main = shots.main_subject(j["shots"]) or ""
            if not got["covers"]:
                why = "The model planned no usable cover. Make again asks it once more."
            for k, c in enumerate(got["covers"], 1):
                try:
                    credits += publish.build_cover(j["shots"][c["shot"]], c, main, folder / f"cover{k}.jpg", folder / "work", plates, reserve, direction)
                    for name in ("plate", "cutout"):      # kept, so the words can be changed later without buying the picture again
                        (folder / f"{name}{k}.png").unlink(missing_ok=True)
                        if (folder / "work" / f"{name}.png").is_file():
                            shutil.copyfile(folder / "work" / f"{name}.png", folder / f"{name}{k}.png")
                    covers.append(dict(c, file=f"publish/job{job_id}/cover{k}.jpg"))
                except publish.PublishError as e:
                    why = str(e)
                    credits += e.credits
            shutil.rmtree(folder / "work", ignore_errors=True)
            with self.cond:
                photos = popups.credit_lines((self.store.job(job_id) or {}).get("popups"))   # a photo whose licence asks for its maker to be named
            kit = {"titles": got["titles"], "description": " ".join([got["description"], *photos]).strip(), "hashtags": got["hashtags"], "covers": covers, "credits": 0.0 if dollars else round(credits, 3),
                   "cover_cost": round(credits, 4) if dollars else 0.0, "service": str(getattr(plates, "name", "Higgsfield")),
                   "made": time.time_ns() // 1_000_000, "error": why if not covers else "", "cost": float(got.get("cost") or 0.0) + (credits if dollars else 0.0), "saved": "", "direction": direction}
        except (publish.openrouter.ModelError, ApiError, OSError, KeyError, IndexError) as e:
            why = str(e) if isinstance(e, (publish.openrouter.ModelError, ApiError)) else f"They could not be made ({type(e).__name__})."
        except EngineStopping:
            return
        finally:
            with self.cond:
                self._kitting.discard(job_id)
                try:
                    j = self.store.job(job_id) if not self.store.closed else None
                    if j is not None:
                        with self.store.tx():
                            if kit is not None:
                                kit["saved"] = self._save_kit_copies(j, kit)
                                self.store.update_job(job_id, publish=kit, cost=round(float(j.get("cost") or 0.0) + kit["cost"], 6),
                                                      credits=round(float(j.get("credits") or 0.0) + kit["credits"], 3))
                                made = "and the cover made" if kit["covers"] else "made, but not the cover"
                                self.store.add_history(job_id, f"Titles, description, hashtags {made}, " + (f"${kit['cover_cost']:.2f} on OpenRouter" if kit.get("cover_cost") else f"{kit['credits']:g} credits") + (f", saved in {kit['saved']}" if kit["saved"] else "")
                                                       + (f". {kit['error']}" if kit["error"] else ""))
                            else:
                                self.store.update_job(job_id, publish=dict(j.get("publish") or {}, error=why or "They could not be made."))
                                self.store.add_history(job_id, f"Titles and covers could not be made. {why}")
                except EngineStopping:
                    pass
                finally:
                    self._changed()
        self.refresh_credits()

    def _save_kit_copies(self, j: dict[str, Any], kit: dict[str, Any]) -> str:
        """Put the titles (a text file) and the covers beside the approved video in the finished folder. Returns that
        folder, or "" when the Short is not approved yet or the folder cannot be written (the panel still has them)."""
        saved = (j["video"] or {}).get("saved")
        if not saved:
            return ""
        video = Path(saved)
        try:
            video.with_name(video.stem + " - titles.txt").write_text(publish.text_file(kit), encoding="utf-8-sig", newline="")
            for k, c in enumerate(kit["covers"], 1):
                src = self._data_file(c["file"])
                if src:
                    shutil.copyfile(src, video.with_name(f"{video.stem} - cover {k}.jpg"))
        except OSError:
            return ""
        return str(video.parent)

    def set_cover_words(self, job_id: int, n: int, lines: Any, punch: Any, style: Any = None) -> dict[str, Any]:
        """Put the user's own words, and his own look for them (size, place, fonts, colours), on cover `n` (from 1):
        redrawn on the picture already bought, so it costs nothing. Returns the job's detail. The copy beside an
        approved video is replaced too."""
        try:
            words, accent = publish.own_words(lines, punch)
            look = publish.own_style(style, len(words))
        except publish.PublishError as e:
            raise ApiError(400, str(e)) from None
        with self.cond:
            j = self._require_job(job_id)
            covers = (j.get("publish") or {}).get("covers") or []
            if job_id in self._kitting:
                raise ApiError(409, "They are being made right now.")
            if not 1 <= n <= len(covers):
                raise ApiError(404, "That cover is not there.")
            folder = self._kit_dir(job_id)
            if not (folder / f"plate{n}.png").is_file():
                raise ApiError(409, "This cover's picture was not kept (it was made by an older version), so its words cannot be changed. Make again makes a new one.")
            self._kitting.add(job_id)
            self._changed()
        why = ""
        try:
            fresh = folder / f"cover{n}.new.jpg"
            publish.compose(folder / f"plate{n}.png", words, accent, fresh, folder / "work", folder / f"cutout{n}.png", look)
            fresh.replace(folder / f"cover{n}.jpg")
        except (publish.PublishError, OSError) as e:
            why = str(e) if isinstance(e, publish.PublishError) else "The cover could not be saved."
        finally:
            shutil.rmtree(folder / "work", ignore_errors=True)
            with self.cond:
                self._kitting.discard(job_id)
                j = self.store.job(job_id)
                kit = (j or {}).get("publish") or {}
                if not why and j is not None and n <= len(kit.get("covers") or []):
                    kit = dict(kit, covers=[dict(c, lines=words, punch=accent, style=look) if i == n - 1 else c for i, c in enumerate(kit["covers"])], made=time.time_ns() // 1_000_000)
                    kit["saved"] = self._save_kit_copies(j, kit)
                    with self.store.tx():
                        self.store.update_job(job_id, publish=kit)
                        self.store.add_history(job_id, "Cover text changed to " + " / ".join(words))
                self._changed()
        if why:
            raise ApiError(500, why)
        return self.job_detail(job_id)

    def job_cover(self, job_id: int, n: int) -> Path:
        with self.cond:
            j = self._require_job(job_id)
        covers = (j.get("publish") or {}).get("covers") or []
        p = self._data_file(covers[n - 1]["file"]) if 1 <= n <= len(covers) else None
        if not p:
            raise ApiError(404, "That cover is not there.")
        return p

    def _kit_view(self, j: dict[str, Any]) -> Optional[dict[str, Any]]:
        """`publish` in the job detail: None on a job that cannot have one yet."""
        if j["stage"] < 8 or not j["video"] or not j["breakdown"]:
            return None
        k = j.get("publish") or {}
        return {"making": j["id"] in self._kitting, "direction": str(k.get("direction") or ""), "titles": list(k.get("titles") or []), "description": k.get("description") or "",
                "hashtags": list(k.get("hashtags") or []), 
                "covers": [{"lines": c["lines"], "shot": c["shot"] + 1, "punch": int(c.get("punch") or 0) + 1, "others": list(c.get("others") or []), "style": c.get("style"),
                            "editable": (self._kit_dir(j["id"]) / f"plate{n}.png").is_file()} for n, c in enumerate(k.get("covers") or [], 1)],
                "credits": float(k.get("credits") or 0.0), "cover_cost": float(k.get("cover_cost") or 0.0),
                "service": str(getattr(self._cover_plates(), "name", "Higgsfield")),   # who would make the next cover picture
                "made": k.get("made") or 0, "error": k.get("error") or "", "saved": k.get("saved") or ""}

    def _finish(self, job_id: int, line: str) -> None:
        self.store.update_job(job_id, status="done", progress=100)
        self.store.set_setting("finished_today", json.dumps(self._finished_today() + [job_id]))
        self.store.add_history(job_id, line)

    def _data_file(self, rel: str) -> Optional[Path]:
        """A file under the data folder, from the relative path stored for it; None when it is missing or the path
        climbs out of the folder. Paths are compared as written, never resolved: when the app is started by a
        program installed from the Microsoft Store, Windows keeps that program's new files in %APPDATA% at a
        second address, a resolved path then no longer sits under the data folder, and every file looked missing."""
        base = os.path.abspath(self.data_dir)
        p = os.path.abspath(os.path.join(base, rel))
        try:
            inside = os.path.normcase(os.path.commonpath([base, p])) == os.path.normcase(base) and os.path.normcase(p) != os.path.normcase(base)
        except ValueError:  # another drive
            inside = False
        return Path(p) if inside and os.path.isfile(p) else None

    def source_video(self, job_id: int) -> str:
        """The id of the Short this job was found from, for the player inside the app: a YouTube id, or a TikTok's ("tt" and its number)."""
        with self.cond:
            j = self._require_job(job_id)
        vid = j.get("video_id") or (idea_video(j.get("idea")) or {}).get("video") or ""
        if not tiktok.is_id(vid) and not re.fullmatch(r"[A-Za-z0-9_-]{6,20}", vid):
            raise ApiError(404, "That job has no source Short to play.")
        return vid

    def job_video(self, job_id: int) -> Path:
        with self.cond:
            j = self._require_job(job_id)
        rel = (j["video"] or {}).get("file")
        if rel:
            p = self._data_file(rel)
            if p:
                return p
        raise ApiError(404, "That job has no rendered video yet.")

    def master_audio(self, job_id: int) -> Path:
        with self.cond:
            j = self._require_job(job_id)
        rel = (j["master"] or {}).get("file")
        if rel:
            p = self._data_file(rel)
            if p:
                return p
        raise ApiError(404, "That job has no finished voice track yet.")

    def _master_view(self, j: dict[str, Any], chunks: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        """What the interface sees of the track. `stale` = a chunk was regenerated after the track was built."""
        m = j["master"]
        if not m:
            return None
        return {"lufs": m["lufs"], "peak": m["peak"], "seconds": m["seconds"], "audio": bool(m.get("file")),
                "stale": bool(m.get("takes")) and m["takes"] != [c["take"] for c in chunks],
                "building": j["id"] in self._remastering, "chunks": m.get("chunks") or []}

    def _remaster(self, job_id: int) -> None:
        """Rebuild a job's voice track on a side thread. Shots and video made for the old track are thrown away:
        a job at Shot plan or later goes back to Shot plan, queued, so they are remade (when Start is on)."""
        try:
            m = None
            try:
                with self._procs.owner(job_id):
                    m = self.build_master(job_id)
                line = f"Voice track rebuilt: {m['lufs']} LUFS, peak {m['peak']} dB, {m['seconds']} s" if m else ""
            except master.MasterError as e:
                line = f"The voice track was not rebuilt: {e}"
            except EngineStopping:
                return
            except JobCancelled:
                line = ""
            except Exception:
                log.exception("rebuilding the voice track of job %s crashed", job_id)
                line = "The voice track was not rebuilt: it failed unexpectedly. Details are in the engine log."
            with self.cond:
                self._remastering.discard(job_id)
                j = self.store.job(job_id)
                if j is not None:
                    with self.store.tx():
                        if line:
                            self.store.add_history(job_id, line)
                        # No worker can be on the job here: the rebuild is refused while one is, and the
                        # dispatcher starts nothing on a job whose track is being rebuilt.
                        if m and j["stage"] >= 5 and j["status"] != "done":
                            self._fresh_count(job_id)
                            self.store.update_job(job_id, stage=5, status="queued", progress=0, note="", shots=[], video=None, rendered=None, sources=None)
                            self.store.add_history(job_id, "Voice changed: shots and video will be remade")
                self._changed()
        except EngineStopping:
            return

    def chunk_audio(self, job_id: int, idx: int, take: Any = None) -> Path:
        """The file behind a chunk's Play button: its current take, or the earlier one numbered `take` when that is
        still kept. ApiError(404) when there is none."""
        with self.cond:
            rel = self.store.chunk_file(job_id, idx)
            if take is not None and str(take).isdigit():
                rel = next((t.get("file") for t in self.store.chunk_takes(job_id, idx) if int(t["take"]) == int(take)), rel)
        if rel:
            p = self._data_file(rel)
            if p:
                return p
        raise ApiError(404, "That chunk has no audio yet.")

    @property
    def stopping(self) -> bool:
        return self._stopping

    def sleep(self, seconds: float) -> None:
        if self._stop_evt.wait(max(0.0, seconds / self.speed)):
            raise EngineStopping()

    def _changed(self) -> None:
        """Call with the lock held after any state change."""
        self.version += 1
        self.cond.notify_all()

    # -- dispatcher -------------------------------------------------------------------------------
    def _dispatch_loop(self) -> None:
        with self.cond:
            while not self._stopping:
                try:
                    before = self.version
                    self._roll_day_locked()
                    if self.version != before:
                        self.cond.notify_all()
                    self._dispatch_locked()
                    self._tick_countdowns()
                except EngineStopping:
                    return
                except Exception:
                    log.exception("dispatcher error")
                self.cond.wait(1.0)

    def _tick_countdowns(self) -> None:
        """While a job counts down to its retry, the state changes once a second (`retry.in_seconds`), so say so:
        the live feed only sends what it is told has changed."""
        now = time.time()
        shown = tuple(math.ceil(j["due"] - now) for j in self.store.queued_jobs() if j["due"] and j["due"] > now) if self.running else ()
        if shown != self._countdown:
            self._countdown = shown
            self._changed()

    def _dispatch_locked(self) -> None:
        if not self.running or self._stopping:
            return
        caps = {"gpu": 1, "cpu": 1, "net": self.parallel}
        total_cap = self.parallel + 1
        used = {"gpu": 0, "cpu": 0, "net": 0}
        total = 0
        for sid, n in self.store.working_stage_counts().items():
            st = self.stage_by_id.get(sid)
            if st is not None:
                used[self._lane(st)] = used.get(self._lane(st), 0) + n
            total += n
        for j in self.store.queued_jobs():  # furthest along first, then oldest
            if total >= total_cap:
                break
            st = self.stage_by_id.get(j["stage"])
            if st is None or st.work is None:
                continue
            if j["id"] in self._remastering:  # its voice track is about to change under whatever would start now
                continue
            if j["due"] and j["due"] > time.time():  # waiting out the pause before an automatic retry; it holds no lane meanwhile
                continue
            lane = self._lane(st)
            if used.get(lane, 0) >= caps.get(lane, 0):
                continue
            self._start_job(j["id"], st)
            used[lane] = used.get(lane, 0) + 1
            total += 1

    def _lane(self, st: Stage) -> str:
        """The lane a stage runs in. Voice is a network stage with Higgsfield and a graphics-card stage with the local
        voice, which shares the one `gpu` slot with Assemble: no local voicing while a video renders, or the reverse."""
        return "gpu" if st.id == VOICE_STAGE and st.lane == "net" and getattr(self.voice_service, "uses_gpu", False) else st.lane

    def _start_job(self, job_id: int, st: Stage) -> None:
        with self.store.tx():
            failed = self._tries(self.store.job(job_id) or {}).get("failed", 0)
            self.store.update_job(job_id, status="working", note="")  # the note was the last failure, while it waited to retry
            self.store.add_history(job_id, f"{st.name} started" + (f" (try {failed + 1} of {self.max_tries})" if failed else ""))
        t = threading.Thread(target=self._run_job, args=(job_id, st), name=f"job-{job_id}-{st.key}", daemon=True)
        self._workers[job_id] = t
        t.start()
        self._changed()

    def _run_job(self, job_id: int, st: Stage) -> None:
        try:
            with self.cond:
                j = self.store.job(job_id)
                if j is None or j["status"] != "working":
                    return
                info = JobInfo(j["id"], j["title"], j["channel"], j["multiple"], j["stage"])
            assert st.work is not None
            with trace.recording() as did:  # what the stage does is kept, so a failure can show it (trace.py)
                try:
                    with self._procs.owner(job_id):
                        st.work(info, StageContext(self, job_id, st))
                except EngineStopping:
                    return
                except JobCancelled:
                    self._tidy_removed(job_id)  # whatever the worker wrote after the job's folders were deleted
                    return
                except StageFailed as e:
                    self._failed(job_id, st, e.note, e.retry, e.cause or e, did.items())
                except Exception as e:
                    log.exception("stage %s crashed for job %s", st.key, job_id)
                    if _folder_trouble(e):  # a folder that is not there or cannot be written to: waiting does not bring it back
                        self._failed(job_id, st, f"{st.name} could not use a file or folder: {e.filename} ({e.strerror or type(e).__name__}). "  # type: ignore[attr-defined]
                                     "Check that the folder is there, that it can be written to and that the drive has room, then press Retry.", False, e, did.items())
                    else:
                        self._failed(job_id, st, f"{st.name} stopped unexpectedly. Details are in the engine log.", True, e, did.items())
                else:
                    self._complete(job_id, st)
        except EngineStopping:
            pass
        finally:
            with self.cond:
                self._workers.pop(job_id, None)
                self.cond.notify_all()

    # -- when a stage fails -------------------------------------------------------------------------
    @staticmethod
    def _tries(j: dict[str, Any]) -> dict[str, Any]:
        """The job's record of failed tries at the stage it is at now ({} when it has none there)."""
        t = j.get("tries") or {}
        return t if t.get("stage") == j.get("stage") else {}

    def _fresh_count(self, job_id: int) -> None:
        """The job's next stage run is a first try again. Call with the lock held, beside the update that moves it."""
        self.store.clear_failures(job_id)
        self.store.update_job(job_id, tries=None)

    def _failed(self, job_id: int, st: Stage, note: str, retry: bool, exc: BaseException, did: list[dict[str, Any]]) -> None:
        """A try of a stage has failed. Worth trying again and tries left: the job goes back to `queued` with the
        reason as its note and starts again by itself after a wait (it holds no lane meanwhile, and nothing starts
        while Start is off). Otherwise it is `stuck` and a problem report is written.

        `retry` is the failure's own answer to "may trying again help?" (errors.Failure). `did` is what the stage
        did during the try (trace.py); it is stored with the failure, for the report.
        One case is neither: Assemble finding a shot without footage. Rendering again cannot make footage appear,
        Footage can, so the job is sent back there, once, by itself. If that does not cure it the job is stuck, and
        the user's Retry sends it through Footage again."""
        kind = "ctx.fail (the stage stopped itself)" if isinstance(exc, StageFailed) else type(exc).__name__
        tb = "" if isinstance(exc, StageFailed) else "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        stuck = False
        with self.cond:
            if self._stopping:  # a failure caused by the shutdown is not the job's: it is queued again at the next start
                return
            if self.store.job_state(job_id) != (st.id, "working"):
                return
            j = self.store.job(job_id)
            assert j is not None
            was = self._tries(j)
            failed = int(was.get("failed") or 0) + 1
            no_footage = st.id == 7 and any(s.get("missing") for s in j["shots"])
            log.warning("job %s: %s failed (try %s of %s, %s): %s", job_id, st.name, failed, self.max_tries, "retry" if retry else "needs the user", note)
            with self.store.tx():
                if failed == 1:
                    self.store.clear_failures(job_id)
                self.store.add_failure(job_id, st.id, note, kind, tb, retry and not no_footage, did)
                if no_footage and not was.get("bounced"):
                    self.store.clear_failures(job_id)
                    self.store.update_job(job_id, stage=6, status="queued", progress=0, note="", tries={"stage": 6, "failed": 0, "bounced": 1})
                    self.store.add_history(job_id, f"{st.name} failed: a shot has no footage, so the job goes back through Footage by itself")
                elif retry and not no_footage and failed < self.max_tries:
                    wait = self.retry_waits[min(failed, len(self.retry_waits)) - 1] / self.speed
                    self.store.update_job(job_id, status="queued", progress=0, note=note, tries={**was, "stage": st.id, "failed": failed, "due": time.time() + wait})
                    self.store.add_history(job_id, f"{st.name} failed (try {failed} of {self.max_tries}): {note}{'' if note.rstrip().endswith(('.', '!', '?')) else '.'} "
                                                   f"Trying again in {math.ceil(wait)} s.")
                else:
                    stuck = True
                    self.store.update_job(job_id, status="stuck", note=note, tries={**was, "stage": st.id, "failed": failed, "due": None, "report": None})
                    self.store.add_history(job_id, f"{st.name} failed (try {failed} of {self.max_tries}): {note}" if retry and failed > 1 else f"{st.name} failed: {note}")
            self._changed()
        if stuck:
            self._write_report(job_id, st, given_up=retry and not no_footage)

    def _write_report(self, job_id: int, st: Stage, given_up: bool) -> None:
        """Write the problem report of a job that has just got stuck, and put its path on the job. The facts are
        read with the lock held; the programs are asked for their versions and the file is written with it released."""
        path: Optional[Path] = None
        try:
            with self.cond:
                facts = self._report_facts(job_id, st)
                folder = self.reports_dir
            if facts is None:
                return
            with self._procs.owner():
                facts["versions"] = report.versions()
            path = report.write(folder, report.file_name(time.localtime(), job_id, st.key, facts["job"]["title"]), report.build(facts))
        except EngineStopping:
            return
        except Exception:
            log.exception("the problem report for job %s could not be written", job_id)
        with self.cond:
            j = self.store.job(job_id)
            if j is None or (j["stage"], j["status"]) != (st.id, "stuck") or not self._tries(j):
                return  # removed or retried meanwhile: the file stays in the folder, the job no longer points at it
            with self.store.tx():
                if path is not None:
                    self.store.update_job(job_id, tries={**j["tries"], "report": str(path)})
                    self.store.add_history(job_id, (f"Stuck after {j['tries']['failed']} tries. " if given_up else "This needs you, so it was not tried again. ") + f"Problem report: {path}")
                else:
                    self.store.add_history(job_id, f"The problem report could not be written to {folder}. Details are in the engine log.")
            self._changed()

    def _report_facts(self, job_id: int, st: Stage) -> Optional[dict[str, Any]]:
        """Everything report.build needs about a stuck job, read in one go with the lock held (`versions` is added
        afterwards). None when the job has gone or is no longer stuck at that stage."""
        j = self.store.job(job_id)
        if j is None or (j["stage"], j["status"]) != (st.id, "stuck"):
            return None
        chunks = self.store.chunks(job_id)
        return {
            "written": time.strftime("%Y-%m-%d %H:%M:%S"), "job": j, "stage_key": st.key, "stage_name": st.name,
            "url": source_url(j),
            "failures": self.store.failures(job_id, st.id), "history": self.store.history(job_id),
            "chunks": chunks, "chunk_files": {c["index"]: self.store.chunk_file(job_id, c["index"]) for c in chunks},
            "voice_label": self.voice_service.label, "max_tries": self.max_tries, "waits": list(self.retry_waits),
            "data_dir": str(self.data_dir), "log": self._log.about(job_id),
            "settings": {"running": self.running, "parallel": self.parallel, "approve_scripts": self.approve_scripts, "popups": self.popups_on, "models": dict(self.models),
                         "credit_cap": self.credit_cap, "spent_today": round(self._spent_today_locked(), 3), "credits": self.credits,
                         "beat_pause": self.beat_pause, "voice": self.voice, "clones_dir": str(self.clones_dir or ""),
                         "qwen_python": str(self.qwen_python or ""), "whisper_python": str(self.whisper_python or ""),
                         "folders": {"library": str(self.library_dir), "finished": str(self.finished_dir), "reports": str(self.reports_dir),
                                     "sounds": str(self.sounds_dir or ""), "music": str(self.music_dir or "")}},
        }

    def _public(self, j: dict[str, Any]) -> dict[str, Any]:
        """A job as the interface sees it: `tries` is how many tries of its current stage have failed (0 normally, 3 on
        a job that stopped after three, kept across a restart), `retry` the countdown while it waits to try again."""
        return dict(public_job(j), tries=int(self._tries(j).get("failed") or 0), retry=self._retry_view(j),
                    qc=qc.brief_of(j.get("qc")) if j["stage"] >= 7 else None)   # the check is of a video: before Assemble there is none

    def _retry_view(self, j: dict[str, Any]) -> Optional[dict[str, int]]:
        """`retry` in the state: set only while the job waits for an automatic retry. `in_seconds` is 0 once the wait
        is over and it only needs a free lane, and while Start is off (nothing counts down then)."""
        t = self._tries(j)
        if j["status"] != "queued" or not t.get("failed"):
            return None
        left = max(0.0, float(t.get("due") or 0.0) - time.time())
        return {"attempt": int(t["failed"]) + 1, "of": self.max_tries, "in_seconds": math.ceil(left) if self.running else 0}

    # -- gates --------------------------------------------------------------------------------------
    def _gated(self, st: Stage) -> bool:
        """Does a job stop at this stage for the user's OK? Review always; Script only while `approve_scripts` is on."""
        return st.gate and (st.id != SCRIPT_STAGE or self.approve_scripts)

    def _open_script_gate(self) -> None:
        """Script approval is off: every job that was waiting only for that OK moves on to Voice. Call with the
        lock held, inside a transaction. A job with an empty script stays: there is nothing to voice."""
        for job_id in self.store.waiting_at(SCRIPT_STAGE):
            j = self.store.job(job_id)
            if j is not None and j["script"].strip():
                self.store.add_history(job_id, "Script approval is off, so this job carries on by itself")
                self._arrive(job_id, SCRIPT_STAGE + 1)

    def set_popups(self, on: Any) -> None:
        """Turn the pop-up pictures on or off for Shorts rendered from now on. A Short already planned keeps its own."""
        if not isinstance(on, bool):
            raise ApiError(400, "popups must be true or false.")
        with self.cond:
            self.store.set_setting("popups", "1" if on else "0")
            self.popups_on = on
            self._changed()

    def _popup_cutout(self, photo: Path, dest: Path) -> float:
        """A person's photo with its background cut away (Higgsfield, 1 credit), counted with the day's cover spend.
        0 and no file when this PC has no Higgsfield or the cutout could not be made: the photo is then shown in a card."""
        plates = self._cover_plates()
        if getattr(plates, "dollars", False):
            return 0.0
        return publish.buy_cutout(plates, photo, dest, self._reserve_cover)

    def plan_popups(self, job_id: int, again: bool = False) -> Optional[dict[str, Any]]:
        """Plan and draw a job's pop-up pictures, once (`again`: once more). Returns what was stored, or None when
        there was nothing to do (switched off, already planned, a sample job). Slow and paid (about a tenth of a
        cent, and a credit for each person cut out), so never called with the lock held. Nothing here fails the
        job: trouble is stored as a note and the Short renders without pictures."""
        tools = self.popup_tools
        with self.cond:
            j = self.store.job(job_id)
            if j is None:
                raise JobCancelled()
            rows = self.store.chunks(job_id)
            on, model = self.popups_on, self.models["script"]
        m = j["master"] or {}
        if tools.off or not on or (j.get("popups") is not None and not again) or not j["shots"] or not j["breakdown"] or not m.get("file") or not m.get("chunks"):
            return None
        texts = [c["text"] for c in rows]
        spans = m["chunks"]
        seconds = float(j["shots"][-1]["end"])
        folder = self.data_dir / "video" / f"job{job_id}" / "popups"
        shutil.rmtree(folder, ignore_errors=True)
        if tools.cutout is None:
            tools = replace(tools, cutout=self._popup_cutout)
        try:
            with self._procs.owner(job_id):
                words = assemble.word_times(spans, texts, assemble.envelope(self.data_dir / m["file"], seconds=seconds + 1.0))
                clips_at = [(float(s["start"]), float(s["end"])) for c, s in zip(rows, spans) if c.get("clip")]   # a played clip fills the screen
                script = " ".join(c["text"] for c in rows if not c.get("clip"))
                got = popups.build(script, j.get("research"), words, seconds, folder, sfx.assets("fonts"), model, tools, blocked=clips_at)
        except (EngineStopping, JobCancelled):
            raise
        except Exception as e:  # noqa: BLE001  a Short is never held up for its pictures
            log.warning("job %s: its pop-up pictures could not be planned: %s", job_id, e)
            got = {"items": [], "cost": 0.0, "credits": 0.0, "notes": [f"The pictures could not be planned: {str(e)[:200]}"]}
        shutil.rmtree(folder / "work", ignore_errors=True)
        with self.cond:
            now = self.store.job(job_id)
            if now is None:
                raise JobCancelled()
            with self.store.tx():
                self.store.update_job(job_id, popups=got, cost=round(float(now.get("cost") or 0.0) + float(got["cost"]), 6))
                n = len(got["items"])
                self.store.add_history(job_id, (f"{n} pop-up picture{'' if n == 1 else 's'} placed: " + ", ".join(f"{i['name'][:40]} at {i['start']:.0f} s" for i in got["items"])) if n
                                       else "No pop-up pictures for this Short" + (f" ({got['notes'][0]})" if got["notes"] else ""))
                for note in got["notes"] if n else []:
                    self.store.add_history(job_id, "Pop-up pictures: " + note)
            self._changed()
        return got

    def set_popup(self, job_id: int, body: Any) -> dict[str, Any]:
        """Switch one pop-up picture on or off ({"index", "on"}), or look for them all again ({"again": true}).
        Nothing is rendered: the next render shows it."""
        if not isinstance(body, dict):
            raise ApiError(400, "Send index and on, or again.")
        if body.get("again") is True:
            with self.cond:
                self._editable(job_id)
            self.plan_popups(job_id, again=True)
        else:
            i, on = body.get("index"), body.get("on")
            if isinstance(i, bool) or not isinstance(i, int) or not isinstance(on, bool):
                raise ApiError(400, "Send index and on, or again.")
            with self.cond:
                j = self._editable(job_id)
                got = j.get("popups") or {}
                if not 0 <= i < len(got.get("items") or []):
                    raise ApiError(404, "That Short has no such pop-up picture.")
                got["items"][i]["on"] = on
                with self.store.tx():
                    self.store.update_job(job_id, popups=got)
                    self.store.add_history(job_id, f"Pop-up picture {'shown' if on else 'hidden'}: {got['items'][i]['name'][:60]}")
                self._changed()
        with self.cond:
            return self._detail_locked(self._require_job(job_id))

    def set_approve_scripts(self, on: Any) -> None:
        """Turn the stop at Script on or off. Off: jobs waiting there move on now, and later ones never stop.
        On: only jobs that have not passed Script yet are affected."""
        if not isinstance(on, bool):
            raise ApiError(400, "approve_scripts must be true or false.")
        with self.cond:
            with self.store.tx():
                self.store.set_setting("approve_scripts", "1" if on else "0")
                self.approve_scripts = on
                if not on:
                    self._open_script_gate()
            self._changed()

    def _complete(self, job_id: int, st: Stage) -> None:
        with self.cond:
            if self.store.job_state(job_id) != (st.id, "working"):
                return
            with self.store.tx():
                self.store.add_history(job_id, f"{st.name} finished")
                if self._gated(st):
                    self._fresh_count(job_id)
                    self.store.update_job(job_id, status="waiting", progress=100)
                    self.store.add_history(job_id, "Script ready, waiting for your OK")
                else:
                    self._arrive(job_id, st.id + 1)
            self._changed()

    def _arrive(self, job_id: int, stage_id: int) -> None:
        """Move a job into a stage, with a fresh count of tries. A gate with no worker (review) parks it `waiting` at once."""
        nxt = self.stage_by_id[stage_id]
        # One thing is carried over: that Assemble has already sent this job back through Footage by itself, until
        # the job is past Assemble, so that it cannot go round for ever.
        old = (self.store.job(job_id) or {}).get("tries") or {}
        tries = {"stage": stage_id, "failed": 0, "bounced": 1} if old.get("bounced") and stage_id <= 7 else None
        self.store.clear_failures(job_id)
        if nxt.work is None and nxt.gate:
            self.store.update_job(job_id, stage=stage_id, status="waiting", progress=100, note="", tries=None)
            self.store.add_history(job_id, "Ready for your review, waiting for your OK")
        else:
            self.store.update_job(job_id, stage=stage_id, status="queued", progress=0, note="", tries=tries)

    # -- scan -------------------------------------------------------------------------------------
    def _scan_loop(self) -> None:
        try:
            while True:
                with self.cond:
                    while not self._stopping and not (self.running or self._sweep_once):
                        self.cond.wait(0.5)
                    if self._stopping:
                        return
                    if self._scan_restart:  # "Scan now": start again from the top, no rest
                        self._scan_restart = False
                        self._scan_pos = 0
                        self._next_sweep = 0.0
                    rest = self._next_sweep - time.monotonic()
                    if rest > 0:
                        self.cond.wait(min(rest, 0.5))
                        continue
                    ch = self.store.next_enabled_channel(self._scan_pos)
                    if ch is None:
                        if self._scan_pos != 0:  # reached the end of the list: one full sweep done
                            self._scan_pos = 0
                            self._sweeps += 1
                            self._next_sweep = time.monotonic() + self.scan_interval / self.speed
                        elif not self._sweep_once:
                            self.cond.wait(0.5)  # nothing enabled; look again shortly
                        self._sweep_once = False  # the sweep "Scan now" asked for is done (or there was nothing to check)
                        continue
                    self.scanning_id = ch["id"]
                    self._changed()
                # The network call: lock released, so the board stays live while YouTube answers.
                found: Optional[scan.ChannelCheck] = None
                problem = ""
                try:
                    found = self.scanner(ch)
                except scan.ScanError as e:
                    problem = str(e)
                except EngineStopping:
                    return
                except Exception:
                    log.exception("scan of %s crashed", ch["handle"])
                    problem = "The check stopped unexpectedly. Details are in the engine log."
                with self.cond:
                    if self._stopping:
                        return
                    self.scanning_id = None
                    self._scan_pos = ch["id"]
                    try:
                        self._apply_scan_locked(ch["id"], found, problem)
                    except EngineStopping:
                        return
                    except Exception:  # one bad result must never end the scan for good
                        log.exception("could not record the scan of %s", ch["handle"])
                        self._scan_errors[ch["id"]] = "The result could not be saved. Details are in the engine log."
                    self._changed()
                if self._stop_evt.wait(SCAN_PAUSE / self.speed):
                    return
        except EngineStopping:
            return

    def _apply_scan_locked(self, channel_id: int, found: Optional[scan.ChannelCheck], problem: str) -> None:
        """Record what one channel check found. A channel paused or removed while it was being checked is ignored."""
        c = self.store.channel(channel_id)
        if c is None or not c["enabled"]:
            self._scan_errors.pop(channel_id, None)
            return
        if found is None:
            self._scan_errors[channel_id] = problem
            log.warning("scan: %s could not be checked: %s", c["handle"], problem)
            return
        self._scan_errors.pop(channel_id, None)
        with self.store.tx():
            learned: dict[str, Any] = {}
            if found.channel_id and not c["channel_id"]:
                learned["channel_id"] = found.channel_id
            if found.name and c["name"] == c["handle"]:  # still showing the bare handle it was added with
                learned["name"] = found.name
            if learned:
                self.store.update_channel(channel_id, **learned)
            if c["role"] != "script":
                return  # footage-only channels are checked but never become script jobs
            name = learned.get("name", c["name"])
            rec = chgames.read(c.get("games"))
            if found.games or found.games_cost:
                chgames.merge(rec, found.games, cost=found.games_cost)
                self.store.update_channel(channel_id, games=chgames.write(rec))
            scored = scan.score(found.shorts, self.now_fn())
            waiting = {j["video_id"]: j for j in self.store.candidates_with_video()}
            seen = self.store.seen_ids([s.video_id for s, _, _ in scored])
            for short, multiple, flagged in scored:
                cand = waiting.get(short.video_id)
                if cand is not None:  # still waiting to be picked: keep its numbers fresh
                    if cand["multiple"] != multiple or cand["views"] != short.views or cand["no_median"]:
                        self.store.update_job(cand["id"], multiple=multiple, views=short.views, no_median=False)
                    continue
                if not flagged or short.video_id in seen:
                    continue
                game = rec["videos"].get(short.video_id)   # None: nobody could say, so it is let through
                if not chgames.allowed(rec, game):
                    self.store.mark_seen(short.video_id)
                    log.info("scan: %s left out, %s is switched off for %s", short.video_id, game or "a Short about no one game", c["handle"])
                    continue
                jid = self.store.create_job(short.title, name, multiple, video_id=short.video_id,
                                            published=short.published, views=short.views)
                if found.lengths.get(short.video_id):
                    self.store.update_job(jid, source_seconds=found.lengths[short.video_id])
                self.store.mark_seen(short.video_id)
                strong = " (strong)" if multiple >= scan.STRONG_MULTIPLE else ""
                self.store.add_history(jid, f"Found by the scan: {short.views:,} views, {multiple}x this channel's usual{strong}")
                self.store.add_history(jid, short.url)

    # -- snapshots --------------------------------------------------------------------------------
    def _state_locked(self) -> dict[str, Any]:
        jobs = self.store.jobs_brief()
        alerts: list[dict[str, Any]] = []
        for j in jobs:
            if j["status"] == "stuck":
                name = self.stage_by_id[j["stage"]].name
                alerts.append({"kind": "stuck", "text": f"Job stuck in {name}: {j['title']}", "job_id": j["id"]})
        waiting = [j for j in jobs if j["status"] == "waiting"]
        if waiting:
            n = len(waiting)
            alerts.append({"kind": "waiting", "text": "1 job waiting for you" if n == 1 else f"{n} jobs waiting for you", "job_id": waiting[0]["id"]})
        rows = self.store.channels()
        failed = [c for c in rows if c["enabled"] and c["id"] in self._scan_errors]
        if failed:
            names = ", ".join(c["name"] for c in failed[:3]) + (f" and {len(failed) - 3} more" if len(failed) > 3 else "")
            alerts.append({"kind": "engine", "text": f"Could not check {names}. {self._scan_errors[failed[0]['id']]}", "job_id": None})
        if self._research["failed"]:
            alerts.append({"kind": "engine", "text": self._research["text"], "job_id": None})
        channels = [
            {"id": c["id"], "name": c["name"], "handle": c["handle"], "channel_id": c["channel_id"], "subs": c["subs"],
             "role": c["role"], "enabled": bool(c["enabled"]), "scanning": c["id"] == self.scanning_id,
             "games": dict(chgames.public(chgames.read(c.get("games"))), busy=c["id"] in self._games_busy, problem=self._games_errors.get(c["id"], ""))}
            for c in rows
        ]
        local = not getattr(self.voice_service, "paid", True)
        return {
            "version": __version__, "brand": house.get()["brand"], "seq": self.version, "dev": self.dev, "sample": True, "running": self.running, "parallel": self.parallel,
            "models": dict(self.models),
            "model_choices": {k: [{"id": i, "name": n, "note": note, "recommended": i == DEFAULT_MODELS[k]} for i, n, note in v]
                              for k, v in MODEL_CHOICES.items()},
            "stages": [dict(s.public(), gate=self._gated(s), lane=self._lane(s),
                            hint="Chunks through the local clone" if s.id == VOICE_STAGE and local else s.hint) for s in self.stages], "channels": channels, "approve_scripts": self.approve_scripts, "popups": self.popups_on,
            "jobs": [dict(self._public(j), edit_state=self._edit_state_brief(j)) for j in jobs], "today": {"finished": len(self._finished_today()), "goal": DAILY_GOAL}, "credits": self.credits, "alerts": alerts,
            # The approved Shorts closed since the app started, the most recently closed first: what Undo brings back.
            "closed": [{"id": c["id"], "title": c["title"]} for c in self.store.closed_jobs()],
            "spend": {"today": round(self._spent_today_locked(), 3), "cap": self.credit_cap}, "beat_pause": self.beat_pause,
            "voice": self._voice_view(),
            "folders": {"library": str(self.library_dir), "finished": str(self.finished_dir), "reports": str(self.reports_dir),
                        "sounds": str(self.sounds_dir or ""), "music": str(self.music_dir or ""), "own": str(self.own_dir)},
            "own": {"percent": self.own_percent, "auto_percent": round(own.AUTO_SHARE * 100), "games": own.games(self.own_dir)},
            "research": {"busy": self._research["busy"], "topic": self._research["topic"], "text": self._research["text"],
                         "ok": self._research["ok"], "cost": self._research["cost"], "spent": self._topic_spent_locked(),
                         "recent": self._recent_topics_locked()},
        }

    def state(self) -> dict[str, Any]:
        with self.cond:
            return self._state_locked()

    def state_and_version(self) -> tuple[int, dict[str, Any]]:
        with self.cond:
            return self.version, self._state_locked()

    def job_detail(self, job_id: int) -> dict[str, Any]:
        with self.cond:
            return self._detail_locked(self._require_job(job_id))

    def _require_job(self, job_id: int) -> dict[str, Any]:
        j = self.store.job(job_id)
        if j is None:
            raise ApiError(404, "There is no job with that id.")
        return j

    def _detail_locked(self, j: dict[str, Any]) -> dict[str, Any]:
        done = (j["rendered"] if j["video"] else None) or {}
        was, now = done.get("shots") or [], places.signature(j["shots"])
        # the shots whose footage is not what the current video shows at their time
        moved = places.moved(was, now) if done else []
        return {
            "job": self._public(j),
            # The problem report written when the job got stuck (report.py); None while it is not stuck.
            "report": (self._tries(j).get("report") or None) if j["status"] == "stuck" else None,
            # The real breakdown when there is one; sample text for jobs that have no source Short.
            # For a job made from an idea, the idea itself stands where the source would.
            "source": breakdown.source_view(j["breakdown"]) or ({"hook": idea_text(j.get("idea")), "beats": []} if idea_text(j.get("idea")) else {"hook": SOURCE_HOOK, "beats": list(SOURCE_BEATS)}),
            "tics": list((j["breakdown"] or {}).get("creator_tics") or []),
            # Which game the Short is mainly about and what the others are named for, in one sentence ("" = not worked out).
            "games": games.line((j["breakdown"] or {}).get("games")),
            # Titles, description, hashtags and covers for posting (publish.py); None before there is a video.
            "publish": self._kit_view(j),
            # The pictures that pop up over the Short: None = never planned. `credit` is who a photo is by (its licence asks for it to be said).
            "popups": {"items": [{k: p.get(k) for k in ("kind", "name", "start", "end", "url", "credit", "cutout")} | {"on": p.get("on", True)} for p in j["popups"].get("items") or []],
                       "notes": list(j["popups"].get("notes") or [])} if j.get("popups") else None,
            "cost": round(float(j.get("cost") or 0.0), 4),
            "credits": round(float(j.get("credits") or 0.0), 3),
            "voice": self._voice_line(j) if j["breakdown"] else "Pretend voice (sample job)",
            "video": dict({k: j["video"].get(k) for k in ("seconds", "encoder", "saved")}, stamp=int(j["video"].get("stamp") or 0)) if j["video"] else None,
            # `match`: the gauge for the text as it is now (rewrite.gauge); `mode`, `seconds`: what the last model draft
            # was (keep, tighten or expand) and how long it should run; `blocks`: what each block of that draft is.
            "script": {"text": j["script"], "editable": j["stage"] == 2, "match": rewrite.gauge(j["breakdown"], j["script"], (j.get("script_plan") or {}).get("blocks")),
                       "mode": (j.get("script_plan") or {}).get("mode"), "seconds": (j.get("script_plan") or {}).get("seconds"),
                       "blocks": (j.get("script_plan") or {}).get("blocks") or []},
            "research": self._research_view(j),
            "clips": self._clips_view(j, self.store.chunks(j["id"])),
            "chunks": self.store.chunks(j["id"]),
            "shots": j["shots"],
            "master": self._master_view(j, self.store.chunks(j["id"])),
            "history": self.store.history(j["id"]),
            # The editor (edit.py). `words` and `cuts` are as the current video has them: the caption words, and when
            # each shot really starts in it (a frame or two off the planned `start`, see assemble.cut_times).
            "edit": edit.whole(j["edit"]),
            "edit_state": self._edit_state(j),
            "words": list(done.get("words") or []),
            "cuts": list(done.get("cuts") or []),
            # false once a shot has been moved, until the next render has made the plate again. The plate from before
            # is still served meanwhile (`plate_old`): it shows the earlier footage in the shots listed in `moved`.
            "plate": bool(done.get("plate")) and not moved,
            "plate_old": bool(done.get("plate")) and bool(moved),
            "moved": moved,
            # What the check of the current video found (qc.py). None when it was never checked, or the check on
            # record is of an earlier video.
            "qc": j.get("qc") if j["video"] and j.get("qc") and (j["qc"].get("stamp") in (None, j["video"].get("stamp"))) else None,
        }

    def _edit_state_brief(self, j: dict[str, Any]) -> dict[str, Any]:
        """`_edit_state` for a job on the board. Only a job at Review, or being rendered again, is read in full; any
        other cannot be edited whatever it holds, which its stage alone says."""
        if (j["stage"], j["status"]) == (8, "waiting") or j["id"] in self._rerendering:
            full = self.store.job(j["id"])
            if full is not None:
                return self._edit_state(full)
        return {"can_edit": False, "changed": False, "rendering": False, "needs_render": False,
                "why": "This Short is already approved and saved." if j["status"] == "done" else "The editor opens once the Short is rendered and waiting at Review."}

    def _edit_state(self, j: dict[str, Any]) -> dict[str, Any]:
        """Whether the job can be edited now (`why` not, in plain words), whether a re-render is running, and whether
        the saved plan or a shot differs from what the current video was rendered with. `needs_render`: the one thing
        in the way is that the video was made before the editor, and rendering it again (which is allowed) cures it."""
        done = j["rendered"] if j["video"] else None
        rendering = j["id"] in self._rerendering
        why = ""
        if not j["breakdown"]:
            why = "This is a sample job. It has no real video to edit."
        elif rendering and j["id"] in self._rereading:
            why = "Reading this Short's footage again first, which takes about a minute and is only needed this once. Then it is rendered and the editor opens."
        elif rendering:
            why = "The video is being rendered again. The editor opens when it has finished."
        elif j["status"] == "done":
            why = "This Short is already approved and saved."
        elif (j["stage"], j["status"]) != (8, "waiting") or not j["video"]:
            why = "The editor opens once the Short is rendered and waiting at Review."
        elif j["id"] in self._saving:
            why = "The video is being saved."
        elif j["id"] in self._remastering:
            why = "The voice track is being rebuilt."
        elif not done or not j["sources"]:
            why = OLD_JOB
        changed = bool(done) and (edit.whole(j["edit"]) != edit.whole(done.get("edit")) or places.signature(j["shots"]) != done.get("shots")
                                  or self._voice_stale(j))
        return {"can_edit": not why, "changed": changed, "rendering": rendering, "needs_render": why == OLD_JOB, "why": why}

    # -- controls ---------------------------------------------------------------------------------
    def set_running(self, running: bool) -> None:
        with self.cond:
            self.running = bool(running)
            if not self.running:
                self.scanning_id = None
                self._sweep_once = False  # Stop also ends a "Scan now" sweep
            self._changed()

    def set_parallel(self, n: Any) -> None:
        if type(n) is not int or not 1 <= n <= MAX_PARALLEL:
            raise ApiError(400, f"Parallel jobs must be a whole number from 1 to {MAX_PARALLEL}.")
        with self.cond:
            self.store.set_setting("parallel", str(n))
            self.parallel = n
            self._changed()

    def set_models(self, models: Any) -> None:
        if not isinstance(models, dict) or not models:
            raise ApiError(400, "models must name at least one stage.")
        for k, v in models.items():
            if k not in DEFAULT_MODELS:
                raise ApiError(400, f"There is no model setting for {k!r}.")
            if not isinstance(v, str) or not re.fullmatch(r"[\w.\-~]+/[\w.\-:]+", v.strip()):
                raise ApiError(400, "A model is written like google/gemini-3.1-flash-lite.")
            if k == "breakdown" and not v.strip().startswith("google/"):
                raise ApiError(400, "Breakdown needs a Gemini model: it is the only kind that can watch the source Short.")
        with self.cond:
            with self.store.tx():
                for k, v in models.items():
                    self.store.set_setting("model_" + k, v.strip())
                    self.models[k] = v.strip()
            self._changed()

    def scan_now(self) -> None:
        """Check every enabled channel once, now. This is not the Start switch: `running` is left as it is, so no
        job starts and nothing is spent. A sweep that is already under way just carries on."""
        with self.cond:
            under_way = (self.running or self._sweep_once) and (
                self.scanning_id is not None or (self._scan_pos != 0 and self.store.next_enabled_channel(self._scan_pos) is not None))
            if not under_way:
                self._scan_restart = True
            self._sweep_once = True
            self._changed()

    # -- topic research ---------------------------------------------------------------------------
    def _recent_topics_locked(self) -> list[str]:
        try:
            got = json.loads(self.store.get_setting("recent_topics") or "[]")
        except ValueError:
            return []
        return [t for t in got if isinstance(t, str)][:topics.MAX_RECENT] if isinstance(got, list) else []

    def _topic_spent_locked(self) -> float:
        """Dollars spent on topic research's model calls, ever."""
        try:
            return round(float(self.store.get_setting("topic_spent") or 0.0), 6)
        except ValueError:
            return 0.0

    def research_topic(self, raw: Any) -> None:
        """Start looking for Shorts on a topic the user typed. Returns at once; the search runs on a side thread.

        This is not the Start switch: `running` is left as it is and no job is started. Searching costs no
        Higgsfield credits; the one cheap model call is counted in `research.cost`. One search at a time.
        """
        topic = topics.clean_topic(raw)
        with self.cond:
            if self._stopping:
                raise EngineStopping()
            if self._research["busy"]:
                raise ApiError(409, f"Still researching {self._research['topic']}. Wait for it to finish, then try again.")
            self.store.set_setting("recent_topics", json.dumps(topics.remember(self._recent_topics_locked(), topic), ensure_ascii=False))
            self._research = {"busy": True, "topic": topic, "text": f"Researching: {topic}", "ok": None, "cost": 0.0, "failed": False}
            self._threads = [t for t in self._threads if t.is_alive()]
            t = threading.Thread(target=self._research_run, args=(topic, self.models["topics"]), name="topic", daemon=True)
            self._threads.append(t)
            t.start()
            self._changed()

    def _seen_ids(self, video_ids: list[str]) -> set[str]:
        with self.cond:
            if self._stopping:
                raise EngineStopping()
            return self.store.seen_ids(video_ids)

    def _research_run(self, topic: str, model: str) -> None:
        """The search itself, off the lock. Whatever happens short of a shutdown, the search ends up marked finished."""
        found: Optional[topics.Result] = None
        problem = ""
        try:
            try:
                with self._procs.owner():
                    found = topics.research(topic, model, self.topic_tools, self.now_fn(), self._seen_ids)
            except topics.TopicError as e:
                problem = str(e)
            except EngineStopping:
                return
            except Exception:
                log.exception("researching %r crashed", topic)
                problem = "The search stopped unexpectedly. Details are in the engine log."
            with self.cond:
                if self._stopping:
                    return
                added = 0
                if found is not None:
                    try:
                        added = self._apply_research_locked(found)
                    except EngineStopping:
                        return
                    except Exception:  # the search must still end, or no other could ever start
                        log.exception("could not record the research of %r", topic)
                        problem = "The results could not be saved. Details are in the engine log."
                if problem:
                    text = f"Could not research {topic}. {problem}"
                    log.warning("topic research: %s", text)
                elif added:
                    text = f"{added} Short{'' if added == 1 else 's'} found for {topic}"
                    if found.unchecked:  # type: ignore[union-attr]
                        text += " (not checked for being on topic: the model did not give a usable answer)"
                else:
                    text = f"No Shorts found for {topic}: {found.reason or 'none were new.'}"  # type: ignore[union-attr]
                self._research = {"busy": False, "topic": topic, "text": text, "ok": bool(added) and not problem,
                                  "cost": round(found.cost, 6) if found else 0.0, "failed": bool(problem)}
                self._changed()
        except EngineStopping:
            return

    def _apply_research_locked(self, found: topics.Result) -> int:
        """Turn a search's offers into candidates, best first, and count its model cost. Returns how many were added.
        A Short that became a job while the search ran (the channel scan found it) is left out."""
        added = 0
        with self.store.tx():
            if found.cost:
                self.store.set_setting("topic_spent", repr(round(self._topic_spent_locked() + found.cost, 6)))
            seen = self.store.seen_ids([r.video_id for r in found.offers])
            for r in found.offers:
                if r.video_id in seen:
                    continue
                jid = self.store.create_job(r.title, r.channel or "Unknown channel", r.multiple or 0.0, video_id=r.video_id,
                                            published=r.published, views=r.views, topic=found.topic, no_median=r.multiple is None)
                if r.seconds:
                    self.store.update_job(jid, source_seconds=float(r.seconds))
                self.store.mark_seen(r.video_id)
                if r.multiple is None:
                    how = "This channel has too few Shorts to say what is usual for it, so it is judged on views alone"
                else:
                    how = f"{r.multiple}x this channel's usual" + (" (strong)" if r.multiple >= scan.STRONG_MULTIPLE else "")
                self.store.add_history(jid, f"Found by researching {found.topic}: {r.views:,} views. {how}")
                self.store.add_history(jid, r.url)
                added += 1
        log.info("topic research %r: %d listed, %d examined, %d offered, model cost $%.5f", found.topic, found.listed, len(found.rows), added, found.cost)
        return added

    # -- channels ---------------------------------------------------------------------------------
    def add_channel(self, handle: Any, role: Any) -> None:
        if role not in ("script", "footage"):
            raise ApiError(400, "Role must be script or footage.")
        h = normalise_handle(handle)
        with self.cond:
            if self.store.channel_handle_exists(h):
                raise ApiError(400, "That channel is already in the list.")
            self.store.add_channel(h, h, None, None, role)
            self._changed()

    def set_channel_enabled(self, channel_id: int, enabled: Any) -> None:
        if not isinstance(enabled, bool):
            raise ApiError(400, "enabled must be true or false.")
        with self.cond:
            if not self.store.set_channel_enabled(channel_id, enabled):
                raise ApiError(404, "There is no channel with that id.")
            self._changed()

    def remove_channel(self, channel_id: int) -> None:
        with self.cond:
            if not self.store.delete_channel(channel_id):
                raise ApiError(404, "There is no channel with that id.")
            self._scan_errors.pop(channel_id, None)
            self._games_errors.pop(channel_id, None)
            self._changed()

    def set_channel_games(self, channel_id: int, body: Any) -> None:
        """Which of a creator's games Shorts are taken from: {"all"?, "other"?, "games"?: {title: on}} (chgames.choose)."""
        with self.cond:
            c = self.store.channel(channel_id)
            if c is None:
                raise ApiError(404, "There is no channel with that id.")
            rec = chgames.read(c.get("games"))
            try:
                chgames.choose(rec, body)
            except ValueError as e:
                raise ApiError(400, str(e)) from None
            self.store.update_channel(channel_id, games=chgames.write(rec))
            self._changed()

    def scan_channel_games(self, channel_id: int) -> None:
        """Look at a creator's latest Shorts and add the games they are about to the creator's list. Returns at once;
        the look runs on a side thread (one small model request, a fraction of a cent). Not the Start switch."""
        with self.cond:
            if self._stopping:
                raise EngineStopping()
            c = self.store.channel(channel_id)
            if c is None:
                raise ApiError(404, "There is no channel with that id.")
            if channel_id in self._games_busy:
                return
            self._games_busy.add(channel_id)
            self._games_errors.pop(channel_id, None)
            self._threads = [t for t in self._threads if t.is_alive()]
            t = threading.Thread(target=self._games_run, args=(c,), name="games", daemon=True)
            self._threads.append(t)
            t.start()
            self._changed()

    def _games_run(self, ch: dict[str, Any]) -> None:
        found: dict[str, str] = {}
        cost, problem = 0.0, ""
        try:
            found, cost = self.game_scanner(ch)
        except EngineStopping:
            return
        except (scan.ScanError, Failure) as e:
            problem = str(e)
        except Exception:
            log.exception("the games of %s could not be scanned", ch["handle"])
            problem = "The scan stopped unexpectedly. Details are in the engine log."
        try:
            with self.cond:
                self._games_busy.discard(ch["id"])
                if self._stopping:
                    return
                c = self.store.channel(ch["id"])
                if c is not None:
                    if problem:
                        self._games_errors[ch["id"]] = problem
                    else:
                        rec = chgames.read(c.get("games"))
                        chgames.merge(rec, found, when=time.strftime("%Y-%m-%d %H:%M"), cost=cost)
                        self.store.update_channel(ch["id"], games=chgames.write(rec))
                        log.info("games of %s: %d Shorts read, %d games on the list, model cost $%.5f", c["handle"], len(found), len(rec["list"]), cost)
                self._changed()
        except EngineStopping:
            return

    # -- jobs -------------------------------------------------------------------------------------
    def create_job(self, **fields: Any) -> int:
        """Direct job creation (seed, scan, tests)."""
        with self.cond:
            jid = self.store.create_job(**fields)
            self._changed()
            return jid

    def add_own(self, url: Any, text: Any) -> Optional[int]:
        """The one box for a Short of the user's own choosing: a link, an idea, or both at once. A link alone is
        remade (add_link); an idea alone is researched and written (add_idea); with both, the link is the source and
        the text is the user's direction for it: what to focus on, the angle to take."""
        u = url.strip() if isinstance(url, str) else ""
        t = text.strip() if isinstance(text, str) else ""
        if u:
            return self.add_link(u, t)
        if t:
            return self.add_idea(t)
        raise ApiError(400, "Paste a link, type an idea, or both.")

    def add_link(self, url: Any, notes: Any = "") -> Optional[int]:
        """A Short the user pasted the address of becomes a job and is queued for Breakdown at once: it was chosen by
        hand, so it is not scored, and it may be one the scan passed over or offered before. Free (one yt-dlp lookup,
        done with the lock released). YouTube or TikTok (`_add_tiktok`; a TikTok is downloaded at Breakdown, see tiktok.py).
        A longer video, up to ideas.LONGEST_SECONDS, is not remade: it is watched for ideas on a side thread (one paid
        request, `_ideas_run`), each idea becomes a candidate to pick, and None is returned at once."""
        text = url.strip() if isinstance(url, str) else ""
        # The user's direction for this link, when they typed one beside it. On a Short or a TikTok it is kept as the
        # job's notes (links.py), which the script writer, the shot planner and the footage matcher are given. On a
        # longer video it also decides which ideas are offered.
        asked = " ".join(notes.split())[:links.MOST_NOTES] if isinstance(notes, str) else ""
        where = tiktok.parse(text)
        if where:
            return self._add_tiktok(where, asked)
        if "tiktok.com" in text.lower():
            raise ApiError(400, "That TikTok address is not a video. Paste the link of one TikTok, such as tiktok.com/@name/video/...")
        vid = links.video_id(text)
        if not vid:
            raise ApiError(400, "That is not a YouTube or TikTok video address. Paste the link of a Short, such as youtube.com/shorts/... or tiktok.com/@name/video/...")

        def on_board() -> None:
            if any(j.get("video_id") == vid for j in self.store.jobs_brief()):
                raise ApiError(409, "That Short is already on the board.")
        with self.cond:
            if self._stopping:
                raise EngineStopping()
            on_board()
        try:
            d = self.topic_tools.details([vid]).get(vid)
        except topics.TopicError as e:
            raise ApiError(502, str(e)) from None
        if not d:
            raise ApiError(400, "YouTube would not show that video. It may be private, removed or age-restricted.")
        row = topics.read_row(topics.Found(vid, "", 0), d, datetime.now(timezone.utc))
        if row.seconds is None or row.seconds > ideas.LONGEST_SECONDS:
            length = "of unknown length" if row.seconds is None else f"{row.seconds / 60:.0f} minutes long"
            raise ApiError(400, f"That video is {length}. A Short is remade, and a longer video is watched for ideas only up to {ideas.LONGEST_SECONDS // 60} minutes.")
        if row.seconds > topics.MAX_SHORT_SECONDS:
            name = row.title or "that video"
            with self.cond:
                if self._stopping:
                    raise EngineStopping()
                if self._research["busy"]:
                    raise ApiError(409, f"Still busy: {self._research['text']}. Wait for it to finish, then try again.")
                self._research = {"busy": True, "topic": name, "text": f"Watching \"{name}\" for ideas" + (" that fit your direction" if asked else ""), "ok": None, "cost": 0.0, "failed": False}
                self._threads = [t for t in self._threads if t.is_alive()]
                t = threading.Thread(target=self._ideas_run, args=(vid, row, ideas.MODEL, asked), name="ideas", daemon=True)
                self._threads.append(t)
                t.start()
                self._changed()
            return None
        with self.cond:
            on_board()
            with self.store.tx():
                jid = self.store.create_job(row.title or "Untitled Short", row.channel or "Unknown channel", 0.0, stage=1, status="queued",
                                            video_id=vid, published=row.published, views=row.views or None, no_median=True)
                self.store.update_job(jid, source_seconds=float(row.seconds))
                self.store.mark_seen(vid)
                self.store.add_history(jid, "Added from a link you pasted" + (f": {row.views:,} views" if row.views else ""))
                self.store.add_history(jid, f"https://www.youtube.com/shorts/{vid}")
                self._direct(jid, asked)
            self._changed()
        log.info("link: %s added as job %d", vid, jid)
        return jid

    def _direct(self, jid: int, asked: str) -> None:
        """Keep the direction the user typed beside a link as the new job's notes. Call inside a transaction."""
        if asked:
            self.store.update_job(jid, brief={"notes": asked, "links": []})
            self.store.add_history(jid, f"Your direction: {asked}")

    def _add_tiktok(self, where: str, asked: str = "") -> int:
        """A pasted TikTok becomes a job queued for Breakdown. `where` is a fixed address from tiktok.parse."""
        with self.cond:
            if self._stopping:
                raise EngineStopping()
        try:
            d = self.topic_tools.tiktok(where)
        except tiktok.TikTokError as e:
            raise ApiError(502, str(e)) from None
        if not d:
            raise ApiError(400, "TikTok would not show that video. It may be private, removed, or not open to this country.")
        if not d["picture"] or not d["seconds"]:
            raise ApiError(400, "That TikTok is a photo post, not a video, so there is nothing to remake.")
        if d["seconds"] > tiktok.MAX_SECONDS:
            raise ApiError(400, f"That TikTok is {d['seconds'] / 60:.0f} minutes long. Only one up to {tiktok.MAX_SECONDS:.0f} s can be remade. Ideas from a longer video work with YouTube links only.")
        vid = d["video_id"]
        with self.cond:
            if any(j.get("video_id") == vid for j in self.store.jobs_brief()):
                raise ApiError(409, "That TikTok is already on the board.")
            with self.store.tx():
                jid = self.store.create_job(d["title"], d["channel"] or "Unknown creator", 0.0, stage=1, status="queued",
                                            video_id=vid, published=d["published"], views=d["views"] or None, no_median=True)
                self.store.update_job(jid, source_seconds=float(d["seconds"]))
                self.store.mark_seen(vid)
                self.store.add_history(jid, "Added from a TikTok link you pasted" + (f": {d['views']:,} views" if d["views"] else ""))
                self.store.add_history(jid, tiktok.address(vid, d["channel"]))
                self._direct(jid, asked)
            log.info("tiktok: %s added as job %d (%.0f s)", vid, jid, d["seconds"])
            self._changed()
            return jid

    def _ideas_run(self, vid: str, row: topics.Row, model: str, asked: str = "") -> None:
        """Watch one longer video for ideas, off the lock, and offer each as a candidate. It shares the topic search's
        one-at-a-time slot and its status line, and its cost is counted with the searches. Whatever happens short of
        a shutdown, the slot ends up free."""
        name = row.title or "that video"
        found: Optional[dict[str, Any]] = None
        problem, cost = "", 0.0
        try:
            try:
                found = ideas.find(vid, float(row.seconds or 0.0), model, self.topic_tools.chat, asked)
                cost = float(found["cost"])
            except ideas.IdeasError as e:
                problem, cost = str(e), float(getattr(e, "cost", 0.0) or 0.0)
            except EngineStopping:
                return
            except Exception:
                log.exception("watching %s for ideas crashed", vid)
                problem = "It stopped unexpectedly. Details are in the engine log."
            with self.cond:
                if self._stopping:
                    return
                added = 0
                try:
                    with self.store.tx():
                        if cost:
                            self.store.set_setting("topic_spent", repr(round(self._topic_spent_locked() + cost, 6)))
                        have = {idea_text(j.get("idea")).lower() for j in self.store.jobs_brief()}
                        for i in (found or {}).get("ideas") or []:
                            text = ideas.text_of(i)
                            if text.lower() in have:
                                continue
                            jid = self.store.create_job(i["title"], row.channel or "Unknown channel", 0.0, published=row.published, no_median=True)
                            self.store.update_job(jid, idea={"text": text, "video": vid, "video_title": row.title, "start": i["start"], "end": i["end"],
                                                             "said": i["said"], "picture": i["picture"]})
                            if i["picture"] == "gameplay":  # the stretch shows the game itself: it is offered to the Footage stage, credited like any link
                                self.store.update_job(jid, brief={"notes": asked, "links": [{"video": vid, "note": "the video this idea was taken from",
                                                                                          "start": i["start"], "end": min(i["end"], i["start"] + links.LONGEST_STRETCH)}]})
                            elif asked:
                                self.store.update_job(jid, brief={"notes": asked, "links": []})
                            self.store.add_history(jid, f"Idea found in \"{name}\" ({ideas.clock(i['start'])} to {ideas.clock(i['end'])}): {i['pitch']}")
                            self.store.add_history(jid, f"https://www.youtube.com/watch?v={vid}&t={int(i['start'])}s")
                            if asked:
                                self.store.add_history(jid, f"Your direction: {asked}")
                            added += 1
                except EngineStopping:
                    return
                except Exception:
                    log.exception("could not record the ideas of %s", vid)
                    problem = "The ideas could not be saved. Details are in the engine log."
                if problem:
                    text = f"Could not get ideas from \"{name}\". {problem}"
                    log.warning("ideas: %s", text)
                elif added:
                    text = f"{added} idea{'' if added == 1 else 's'} found in \"{name}\". Pick the ones you want"
                else:
                    text = f"No idea found in \"{name}\" that " + ("fits your direction" if asked else "would stand alone as a Short") if not (found or {}).get("ideas") else f"The ideas in \"{name}\" are already on the board"
                self._research = {"busy": False, "topic": name, "text": text, "ok": bool(added) and not problem, "cost": round(cost, 6), "failed": bool(problem)}
                log.info("ideas: %s watched by %s, %d offered, model cost $%.5f", vid, model, added, cost)
                self._changed()
        except EngineStopping:
            return

    def add_idea(self, text: Any) -> int:
        """An idea the user typed becomes a job and is queued at once: a topic, or a paragraph of direction. It has no
        source Short. Its Breakdown asks nothing of anyone (breakdown.of_idea); the Script stage researches it and
        writes it from the facts found (research.idea), and stops when there are none. Adding it costs nothing."""
        if not isinstance(text, str):
            raise ApiError(400, "Type the idea as text.")
        idea = "\n".join(" ".join(line.split()) for line in text.strip().splitlines() if line.strip())
        if len(idea) < IDEA_MIN:
            raise ApiError(400, "Say a little more: name the game, company or event and what the video is about.")
        if len(idea) > IDEA_MAX:
            raise ApiError(400, f"That is {len(idea):,} characters. Keep the idea under {IDEA_MAX:,}: it is a direction, not a script.")
        with self.cond:
            if self._stopping:
                raise EngineStopping()
            if any(idea_text(j.get("idea")).lower() == idea.lower() for j in self.store.jobs_brief()):
                raise ApiError(409, "That idea is already on the board.")
            with self.store.tx():
                jid = self.store.create_job(idea_title(idea), IDEA_CHANNEL, 0.0, stage=1, status="queued", no_median=True)
                self.store.update_job(jid, idea={"text": idea})
                self.store.add_history(jid, "Added from your idea. Its facts are researched at Script")
                self.store.add_history(jid, idea)
            self._changed()
        log.info("idea: added as job %d (%d characters)", jid, len(idea))
        return jid

    def job_action(self, job_id: int, action: Any, chunk: Any = None, own_choice: Any = None, brief: Any = None, direction: Any = None) -> None:
        """`own_choice` goes with a Start again only: {"percent": "auto" or 0 to 100, "games": [names] or None}, how
        much of the new Short shows the user's own footage and of which games (left out = the setting in force)."""
        if action not in ACTIONS:
            raise ApiError(400, "Unknown action.")
        if own_choice is not None:
            games_chosen = own_choice.get("games") if isinstance(own_choice, dict) else 0
            if not str(action).startswith("restart") or not (games_chosen is None or (isinstance(games_chosen, list) and all(isinstance(g, str) for g in games_chosen))):
                raise ApiError(400, "own goes with a Start again, as {\"percent\": \"auto\" or 0 to 100, \"games\": a list of names or null}.")
            try:
                own_choice = {"percent": own.percent_of(own_choice.get("percent")), "games": games_chosen}
            except ValueError as e:
                raise ApiError(400, str(e)) from None
        if brief is not None:
            if not str(action).startswith("restart"):
                raise ApiError(400, "Notes and links go with a Start again.")
            try:
                brief = links.read(brief)
            except ValueError as e:
                raise ApiError(400, str(e)) from None
        if direction is not None:
            if action != "kit":
                raise ApiError(400, "A direction goes with making the titles and covers.")
            try:
                direction = publish.direction_of(direction)
            except ValueError as e:
                raise ApiError(400, str(e)) from None
        after = target = None
        with self.cond:
            j = self._require_job(job_id)
            self._kit_asked = direction if action == "kit" else None   # read by _do_kit, under this same lock
            if job_id in self._saving:  # its approved video is being copied right now
                raise ApiError(409, "Still saving.")
            if job_id in self._rerendering and action not in ("remove", "skip"):  # removing it ends the render
                raise ApiError(409, RENDERING)
            if action == "approve" and (j["stage"], j["status"]) == (8, "waiting") and j["video"] and job_id not in self._remastering:
                self._saving.add(job_id)
                target = self._finished_target(j)
            else:
                with self.store.tx():
                    after = self._do_restart(j, chunk, START_OF[action], own_choice, brief) if action in START_OF else getattr(self, f"_do_{action}")(j, chunk)
                self._changed()
        # Slow file work is done with the lock released, so the board stays live however slow the drive is.
        if target is not None:
            self._approve_saved(j, target)
            self._kit_on_approval(job_id)
        elif after is not None:
            after()

    def _do_pick(self, j: dict[str, Any], _chunk: Any) -> None:
        if j["status"] != "candidate":
            raise ApiError(409, "Only a candidate can be picked.")
        self.store.update_job(j["id"], stage=1, status="queued", progress=0, note="", tries=None)
        self.store.add_history(j["id"], "Picked from the ideas found in a video" if idea_text(j.get("idea")) else "Picked from topic research" if j.get("topic") else "Picked from the scan")

    def _do_remove(self, j: dict[str, Any], _chunk: Any) -> Callable[[], None]:
        """Delete the job's rows now; its child processes and folders are dealt with once the lock is released."""
        self.store.delete_job(j["id"])
        self.store.set_setting("finished_today", json.dumps([i for i in self._finished_today() if i != j["id"]]))

        self._rerendering.discard(j["id"])

        def after() -> None:
            self._procs.end_job(j["id"])  # a render or a download in flight for it ends here (a purchase is left to finish)
            self._tidy_removed(j["id"])

        return after

    def _do_close(self, j: dict[str, Any], _chunk: Any) -> None:
        """Take an approved Short off the board once it is posted. Nothing is deleted yet: Undo (`reopen`) brings it
        back, the most recently closed first, until the engine next starts."""
        if j["status"] != "done":
            raise ApiError(409, "Only an approved Short can be closed.")
        if j.get("closed"):
            raise ApiError(409, "This Short is already closed.")
        self.store.update_job(j["id"], closed=time.time())
        self.store.add_history(j["id"], "Closed: taken off the board. Undo brings it back until the app is next started")

    def _do_reopen(self, j: dict[str, Any], _chunk: Any) -> None:
        if not j.get("closed"):
            raise ApiError(409, "This Short is not closed.")
        self.store.update_job(j["id"], closed=None)
        self.store.add_history(j["id"], "Brought back to the board")

    def _purge_closed(self) -> None:
        """At startup: the Shorts closed in the last run are removed for good, exactly as Remove does it. The saved
        video and its titles and covers in the finished folder are kept."""
        for c in self.store.closed_jobs():
            self.store.delete_job(c["id"])
            shutil.rmtree(self._audio_dir(c["id"]), ignore_errors=True)
            shutil.rmtree(self.data_dir / "video" / f"job{c['id']}", ignore_errors=True)

    def _tidy_removed(self, job_id: int) -> None:
        """Delete a removed job's own folders. Safe to call again whenever a late file may have landed. The copy in
        the finished folder is kept. Job ids are never reused, so a folder with this id can belong to nothing else."""
        with self.cond:
            if self.store.job_exists(job_id):
                return
        shutil.rmtree(self._audio_dir(job_id), ignore_errors=True)
        shutil.rmtree(self.data_dir / "video" / f"job{job_id}", ignore_errors=True)
        shutil.rmtree(self._kit_dir(job_id), ignore_errors=True)

    _do_skip = _do_remove

    def _do_restart(self, j: dict[str, Any], _chunk: Any, start: str = "all", own_choice: Optional[dict[str, Any]] = None,
                    brief: Optional[dict[str, Any]] = None) -> Callable[[], None]:
        """Start again: a new job from the same source Short, so the topic is made again with whatever the app can
        do now. The new job takes the old one's place: once it exists (with its own copies of whatever it keeps) the
        old job is removed like any removed job, card, video and working files (Richard, 2026-12-03). A file already
        approved and saved to the finished folder stays there. `start` says how much is made again:
          "all"    everything, from the Breakdown.
          "voice"  the script is kept (and the breakdown, research and clips under it); the voice is bought again,
                   then the shots, the footage and the video are made.
          "edit"   the script and the voice takes are kept (the takes are copied, nothing is bought); the track is
                   joined again, then the shots, the footage and the video are made."""
        if not (j["status"] == "done" or (j["stage"], j["status"]) == (8, "waiting")):
            raise ApiError(409, "Only a finished Short, or one waiting at Review, can be started again.")
        if not j.get("video_id") and not idea_text(j.get("idea")):
            raise ApiError(409, "This job has no source Short to start again from.")
        files: dict[int, str] = {}
        if start != "all":
            if not j["breakdown"] or not (j["script"] or "").strip():
                raise ApiError(409, "This job has no script of its own to keep. Start it again from the beginning instead.")
        if start == "edit":
            rows = self.store.chunks(j["id"])
            files = {c["index"]: self.store.chunk_file(j["id"], c["index"]) or "" for c in rows}
            if not rows or any(c["status"] != "ready" for c in rows) or not all(f and (self.data_dir / f).is_file() for f in files.values()):
                raise ApiError(409, "This job's voice takes are no longer all on this PC, so the voice cannot be kept. Start again from the voice instead.")
        first = {"all": 1, "voice": VOICE_STAGE, "edit": 4}[start]
        jid = self.store.create_job(j["title"], j["channel"], j["multiple"] or 0.0, stage=first, status="queued", video_id=j["video_id"],
                                    published=j.get("published"), views=j.get("views"), topic=j.get("topic"), no_median=bool(j.get("no_median")),
                                    script=j["script"] if start != "all" else "", variant=j["variant"] if start != "all" else 0)
        if j.get("source_seconds"):
            self.store.update_job(jid, source_seconds=float(j["source_seconds"]))
        if idea_text(j.get("idea")):
            self.store.update_job(jid, idea=j["idea"])
        if own_choice is not None:  # how much of the new Short shows the user's own footage, chosen in the Start again window
            self.store.update_job(jid, own=own_choice)
        if brief is None:  # nothing was said this time: what was asked of the old job still holds for the new one
            brief = links.stored(j.get("brief"))
        asked = bool(brief["notes"] or brief["links"])
        if asked:
            self.store.update_job(jid, brief=brief)
        if start != "all":
            self.store.update_job(jid, breakdown=j["breakdown"], written=j.get("written"), research=j.get("research"), clips=j.get("clips"),
                                  script_plan=j.get("script_plan"))
        if start == "edit":
            dest = self._audio_dir(jid)
            dest.mkdir(parents=True, exist_ok=True)
            copied = {}
            for idx, f in files.items():
                shutil.copy2(self.data_dir / f, dest / Path(f).name)
                copied[idx] = (Path("audio") / f"job{jid}" / Path(f).name).as_posix()
            self.store.copy_chunks(j["id"], jid, copied)
        what = {"all": "made again from the Breakdown", "voice": "with its script kept: voiced again, then cut again",
                "edit": "with its script and voice kept: new shots, new footage, a new video"}[start]
        if own_choice is not None:
            share = "an automatic share" if own_choice["percent"] is None else "none" if own_choice["percent"] == 0 else f"{own_choice['percent']}%"
            what += f". Your own footage: {share}" + ("" if own_choice["games"] is None or own_choice["percent"] == 0 else f", of {', '.join(own_choice['games']) or 'no game'}")
        if asked:
            what += ". With your " + " and ".join(x for x in ("notes" if brief["notes"] else "", f"{len(brief['links'])} link{'s' if len(brief['links']) > 1 else ''}" if brief["links"] else "") if x)
        self.store.add_history(jid, f"Started again: the same source Short as job {j['id']}, {what}. Job {j['id']} was removed; a file it had saved is kept")
        return self._do_remove(j, None)

    def _do_restart_voice(self, j: dict[str, Any], chunk: Any) -> Callable[[], None]:
        return self._do_restart(j, chunk, "voice")

    def _do_restart_edit(self, j: dict[str, Any], chunk: Any) -> Callable[[], None]:
        return self._do_restart(j, chunk, "edit")

    def _do_approve(self, j: dict[str, Any], _chunk: Any) -> None:
        if j["status"] != "waiting":
            raise ApiError(409, "That job is not waiting for your approval.")
        if j["stage"] == 2:
            if not j["script"].strip():
                raise ApiError(409, "The script is empty. Write or rewrite it before approving.")
            self.store.add_history(j["id"], "Script approved")
            self._arrive(j["id"], 3)
        elif j["stage"] == 8:
            if j["id"] in self._remastering:
                raise ApiError(409, "The voice track is being rebuilt. Approve when it has finished.")
            # Only a sample job gets here: it has no video. A rendered Short is approved by _approve_saved, which
            # saves the file first. Nothing is posted anywhere: the file is handed over for upload by hand.
            self._finish(j["id"], "Approved")
        else:
            raise ApiError(409, "That job is not waiting for your approval.")

    def _do_retry(self, j: dict[str, Any], _chunk: Any) -> None:
        waiting = self._tries(j) if j["status"] == "queued" else {}
        if waiting.get("failed"):
            # Waiting for an automatic retry: Retry means "now". The rest of the wait is skipped and the count stays
            # as it is (this is still try 2 or 3). With Start off it stays queued, like everything else.
            self.store.update_job(j["id"], tries={**waiting, "due": None})
            self.store.add_history(j["id"], "Retry requested: not waiting any longer", skip_if_same_as_last=True)
            return
        if j["status"] != "stuck":
            raise ApiError(409, "Only a stuck job can be retried.")
        self._fresh_count(j["id"])  # the user's Retry is a new start: three tries again
        if j["stage"] == 7 and any(s.get("missing") for s in j["shots"]):
            # Assemble cannot make footage appear, so running it again would stick the job for good. Footage can:
            # it refills every shot that has no clip.
            self.store.update_job(j["id"], stage=6, status="queued", progress=0, note="")
            self.store.add_history(j["id"], "Retry requested: a shot has no footage, so the job goes back through Footage")
            return
        self.store.update_job(j["id"], status="queued", progress=0, note="")
        self.store.add_history(j["id"], "Retry requested")

    def _do_rewrite(self, j: dict[str, Any], _chunk: Any) -> None:
        if j["stage"] != 2:
            raise ApiError(409, "A rewrite only works while the job is at the Script stage.")
        if j["status"] == "working":
            raise ApiError(409, "The script is still being written. Try again in a moment.")
        variant = j["variant"] + 1
        if j["breakdown"]:
            # Real job: keep the current text in the editor and queue the job; the Script worker sees the higher
            # variant, asks the model for a different version and replaces the text when it arrives.
            self._fresh_count(j["id"])
            self.store.update_job(j["id"], variant=variant, status="queued", progress=0, note="")
            self.store.add_history(j["id"], "Rewrite requested")
            return
        # Sample job: the next pretend variant is written now, so the editor never goes blank (even while stopped).
        self._fresh_count(j["id"])
        self.store.update_job(j["id"], script=REWRITES[variant % len(REWRITES)], variant=variant, status="queued", progress=0, note="")
        self.store.add_history(j["id"], "Rewrite requested")

    def _do_regen_chunk(self, j: dict[str, Any], chunk: Any) -> None:
        if j["stage"] < 3:
            raise ApiError(409, "Voice chunks only exist once the job has reached Voice.")
        if j["status"] == "done":
            raise ApiError(409, "This Short is already approved and saved. A new take would cost credits and change nothing.")
        if isinstance(chunk, bool) or not isinstance(chunk, int):
            raise ApiError(400, "regen_chunk needs a chunk number.")
        chunks = self.store.chunks(j["id"])
        if not chunks:
            raise ApiError(409, "The voice track has not started yet.")
        c = next((c for c in chunks if c["index"] == chunk), None)
        if c is None:
            raise ApiError(404, f"That job has no chunk {chunk}.")
        # A chunk left `pending` on a job already past Voice (its regeneration was interrupted and the old take's
        # file is gone) has no worker coming for it, so Regenerate must work on it too.
        if c.get("clip"):
            raise ApiError(409, "That chunk is a played clip with its own sound, not a voice take, so there is nothing to regenerate.")
        if (j["id"], chunk) in self._buying or not (c["status"] == "ready" or (c["status"] == "pending" and j["stage"] > 3)):
            raise ApiError(409, "That chunk is still being generated.")
        self._buying.add((j["id"], chunk))  # the chunk is this regeneration's from now until its thread ends
        self.store.update_chunk(j["id"], chunk, status="generating", progress=0)
        self.store.add_history(j["id"], f"Chunk {chunk + 1} regenerating")
        self._spawn_regen(j["id"], chunk)

    def _do_remaster(self, j: dict[str, Any], _chunk: Any) -> None:
        if not j["breakdown"] or not (j["master"] or {}).get("file"):
            raise ApiError(409, "That job has no finished voice track to rebuild.")
        if (j["stage"], j["status"]) == (4, "working") or j["id"] in self._remastering:
            raise ApiError(409, "The voice track is being built right now.")
        if j["status"] == "done":
            raise ApiError(409, "This Short is already approved and saved, so its voice track is not rebuilt.")
        if j["stage"] >= 5 and j["status"] == "working":
            # The shots or the video being made right now are timed to the current track. Refused rather than
            # cancelled: a worker only notices a change at its next progress call, and a job put back in the
            # queue could be started again before the old worker has gone, leaving two on one job. The wait is
            # short. Asked again once the stage has finished, the rebuild sends the job back to Shot plan.
            name = self.stage_by_id[j["stage"]].name
            if not self.running:  # a worker parked by Stop stays `working` until Start lets it finish
                raise ApiError(409, f"{name} is paused part way through this job. Press Start to let it finish, then rebuild the voice track.")
            raise ApiError(409, f"{name} is working on this job right now. Rebuild the voice track when it has finished.")
        if any(c["status"] != "ready" for c in self.store.chunks(j["id"])):
            raise ApiError(409, "A chunk is still being generated. Rebuild the track when it is ready.")
        self._remastering.add(j["id"])
        self.store.add_history(j["id"], "Voice track rebuild requested")
        self._threads = [t for t in self._threads if t.is_alive()]
        t = threading.Thread(target=self._remaster, args=(j["id"],), name=f"remaster-{j['id']}", daemon=True)
        self._threads.append(t)
        t.start()

    def save_script(self, job_id: int, text: Any) -> dict[str, Any]:
        if not isinstance(text, str):
            raise ApiError(400, "text must be a string.")
        if len(text) > MAX_SCRIPT_CHARS:
            raise ApiError(400, "That script is too long.")
        with self.cond:
            j = self._require_job(job_id)
            if j["stage"] != 2:
                raise ApiError(409, "The script can only be edited while the job is at the Script stage.")
            with self.store.tx():
                self.store.update_job(job_id, script=text)  # no stage or status change, ever
                self.store.add_history(job_id, "Script edited", skip_if_same_as_last=True)
            self._changed()
            return self._detail_locked(self.store.job(job_id))  # type: ignore[arg-type]

    # -- the editor -------------------------------------------------------------------------------
    def _kit(self, plan: Optional[dict[str, Any]]) -> dict[str, Any]:
        """The files an edit plan names, looked up in the sound library (sounds are measured here if they never
        were). A sound or track that has gone or cannot be read is None in the kit, with its name in `names` when
        that is known: the render then stops and says which (assemble.missing_sound), it never leaves one out."""
        if not plan:
            return {}
        with self.cond:
            sounds_dir, music_dir = self.sounds_dir, self.music_dir
        kit: dict[str, Any] = {"sounds": {}, "names": {}, "whooshes": [], "track": None}
        for sid in [s["sound"] for s in plan["sounds"]] + [t["sound"] for t in plan.get("transitions") or [] if t.get("sound")]:
            if sid not in kit["sounds"]:
                kit["sounds"][sid] = self.sfx.sound(sid, sounds_dir)
                kit["names"][sid] = self.sfx.name(sid)
        if plan["whoosh_on_cuts"]:
            kit["whooshes"] = self.sfx.cut_whooshes()
        if plan["music"]["track"]:
            kit["track"] = self.sfx.track(plan["music"]["track"], music_dir)
        return kit

    def render_job(self, job_id: int, progress: Optional[Callable[[float], None]] = None) -> dict[str, Any]:
        """Render a job's Short from its shots, voice track and saved edit: {"video", "rendered", "result"}, for the
        caller to store (`video` and `rendered` go on the job together). Slow, so never called with the lock held.

        `rendered` is what the video was made from: the plan, where each shot's footage was, the caption words, when
        each shot starts and the plate. The plate (the editor's small copy of the picture) depends only on the shots,
        so it is made again only when they have changed or it is missing. A job made before the editor has no table
        of its sources: it is rebuilt here from the files its shots use, which is what makes such a job editable.
        Raises assemble.AssembleError in plain words, JobCancelled when the job has gone."""
        with self.cond:
            j = self.store.job(job_id)
            if j is None:
                raise JobCancelled()
            rows = self.store.chunks(job_id)
            texts = [c["text"] for c in rows]
        plan, plan_shots, m, before = j["edit"], j["shots"], j["master"] or {}, j["rendered"] or {}
        # SCRIPT side: a clip whose picture already carries its words as captions gets none of ours drawn over them.
        burned = {r["n"] for r in j.get("clips") or [] if r.get("captions") is False}
        no_captions = [(s["start"], s["end"]) for c, s in zip(rows, m.get("chunks") or []) if c.get("clip") in burned]
        if plan_shots and not j["sources"] and all(s.get("file") and not s.get("missing") for s in plan_shots):
            with self.cond:  # the bar stands still for this minute, so the board says what is going on (`_edit_state`)
                self._rereading.add(job_id)
                self._changed()
            try:
                table = places.table_from_shots(plan_shots, self.data_dir / "footage")
            except (footage.FootageError, OSError) as e:
                log.warning("job %s: its footage could not be read again, so it stays as it is: %s", job_id, e)
                table = None
            finally:
                with self.cond:
                    self._rereading.discard(job_id)
                    self._changed()
            if table is not None:
                plan_shots = places.with_src(plan_shots, table)
                with self.cond:
                    if not self.store.update_job(job_id, shots=plan_shots, sources=table):
                        raise JobCancelled()
                    self._changed()
        video = self.data_dir / "video" / f"job{job_id}" / "short.mp4"
        plate = video.with_name("plate.mp4")
        places_now = places.signature(plan_shots)
        kept = before.get("plate") if before.get("shots") == places_now and (self.data_dir / str(before.get("plate") or "missing")).is_file() else None
        pops = [{"file": str(video.with_name("popups") / str(p.get("file"))), "start": p["start"], "end": p["end"]}
                for p in (j.get("popups") or {}).get("items") or [] if p.get("on", True)]
        with self._gpu():  # never while a local voice take has the card
            r = assemble.render(plan_shots, self.data_dir / (m.get("file") or "missing"), m.get("chunks") or [], texts, video,
                                plan=plan, kit=self._kit(plan), plate=None if kept else plate, progress=progress, no_captions=no_captions, popups=pops)
        rel = lambda path: path.relative_to(self.data_dir).as_posix()
        # `stamp` changes with every render, whatever its length: the screen puts it in the video's address so a
        # player never goes on showing the render before (two renders of one Short are the same length).
        return {"video": {"file": rel(video), "seconds": r["seconds"], "encoder": r["encoder"], "saved": "", "stamp": time.time_ns() // 1_000_000},
                "rendered": {"edit": edit.whole(plan), "shots": places_now, "words": r["captions"], "cuts": r["cuts"],
                             "plate": kept or (rel(plate) if r["plate"] else None), "audio": r["audio"]},
                "result": r}

    def _seen(self, done: dict[str, Any]) -> dict[str, Any]:
        """What the check needs to know of a render (a `render_job` result): its files, its cuts and its length."""
        plate = done["rendered"].get("plate")
        return {"video": self.data_dir / done["video"]["file"], "plate": self.data_dir / plate if plate else None,
                "cuts": list(done["rendered"].get("cuts") or []), "seconds": float(done["video"]["seconds"])}

    def check_render(self, job_id: int, done: dict[str, Any], repair: bool = False) -> dict[str, Any]:
        """The second half of Assemble: look at a render (a `render_job` result not yet stored) and say what is wrong
        with its shots (qc.py). With `repair`, shots that can be cured are changed and the Short is rendered ONCE
        more; the result returned is then that second render. Gives back the render to store, with "qc" added
        (None when the check is switched off). Slow, so never called with the lock held.

        Nothing the check does can fail the job: its own trouble becomes "The check could not be run: ..." in the
        result. Only a job that has gone (JobCancelled) or a shutdown ends it early."""
        tools = self.qc_tools
        with self.cond:
            j = self.store.job(job_id)
            if j is None:
                raise JobCancelled()
            model = self.models["qc"]
        if tools.off or not j["shots"]:
            return dict(done, qc=None)
        latest = [done]

        def say(text: str) -> None:
            with self.cond:
                if self.store.job_exists(job_id):
                    self.store.add_history(job_id, text)
                    self._changed()

        def render(shots: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
            with self.cond:
                if not self.store.update_job(job_id, shots=shots):
                    raise JobCancelled()
                self.store.add_history(job_id, "The check found shots it can fix, so the video is rendered once more")
                self._changed()
            try:
                again = self.render_job(job_id)
            except assemble.AssembleError as e:   # the first video is whole (a render only replaces it when it has finished)
                with self.cond:
                    if not self.store.update_job(job_id, shots=j["shots"]):
                        raise JobCancelled() from None
                    self.store.add_history(job_id, f"The fixed shots could not be rendered, so the first video is kept: {e}")
                    self._changed()
                return None
            latest[0] = again
            return self._seen(again)

        try:
            got = qc.run(j["shots"], j["sources"], self._seen(done), model=model, cache=self.data_dir / "footage",
                         work=self.data_dir / "video" / f"job{job_id}" / "check_work", tools=tools, log=say, render=render if repair else None)
            found, cost = got["qc"], got["cost"]
        except (JobCancelled, EngineStopping):
            raise
        except Exception:
            log.exception("the check of job %s's video crashed", job_id)
            found, cost = qc.failed("it stopped unexpectedly. Details are in the engine log."), 0.0
        with self.cond:
            now = self.store.job(job_id)
            if now is None:
                raise JobCancelled()
            if cost:
                self.store.update_job(job_id, cost=round(float(now.get("cost") or 0.0) + cost, 6))
        return dict(latest[0], qc=dict(found, stamp=latest[0]["video"].get("stamp")))

    @staticmethod
    def render_line(r: dict[str, Any]) -> str:
        """One history line about a finished render."""
        a = r.get("audio")
        return (f"{r['seconds']} s at {r['width']}x{r['height']} on {r['encoder']}, {r['words']} caption words"
                + (f", {r['transitions']} transition{'s' if r['transitions'] > 1 else ''}" if r.get("transitions") else "")
                + (f"; sound mixed to {a['lufs']} LUFS, peak {a['peak']} dB, with {a['sounds']} sounds" + (" and music" if a["music"] else "") if a else ""))

    def _do_rerender(self, j: dict[str, Any], _chunk: Any) -> None:
        """Render the Short again, now, whether or not Start is on: it costs nothing. The job is `working` at
        Assemble while it runs, so it holds the one render slot and nothing else can act on it."""
        if not j["breakdown"]:
            raise ApiError(409, "This is a sample job. It has no real video to render.")
        if j["status"] == "done":
            raise ApiError(409, "This Short is already approved and saved, so it is not rendered again.")
        if (j["stage"], j["status"]) != (8, "waiting") or not j["video"]:
            raise ApiError(409, "A Short can be rendered again once it is waiting at Review.")
        if j["id"] in self._remastering:
            raise ApiError(409, "The voice track is being rebuilt. Render again when it has finished.")
        if any(c["status"] == "generating" for c in self.store.chunks(j["id"])):
            raise ApiError(409, "A voice clip is still being generated. Render again when it is ready.")
        if self.store.working_stage_counts().get(7):
            raise ApiError(409, "Another video is rendering.")
        self._rerendering.add(j["id"])
        self.store.update_job(j["id"], stage=7, status="working", progress=10, note="")
        self.store.add_history(j["id"], "Rendering again with your edits")
        self._threads = [t for t in self._threads if t.is_alive()]
        t = threading.Thread(target=self._rerender, args=(j["id"],), name=f"rerender-{j['id']}", daemon=True)
        self._threads.append(t)
        t.start()

    def _rerender(self, job_id: int) -> None:
        """The re-render itself, off the lock. However it ends short of a shutdown, the job is back waiting at
        Review: with the new video, or with the one it had and the reason in its note and history."""
        try:
            done, why = None, ""
            try:
                with self._procs.owner(job_id):
                    self._fit_to_voice(job_id)   # a voice clip changed in the editor: the track is joined again and the Short fitted to it
                    done = self.render_job(job_id, lambda pct: self._rerender_progress(job_id, pct))
                    done = self.check_render(job_id, done)   # report only: the user is editing, so nothing is changed for them
            except master.MasterError as e:
                why = f"The voice track could not be joined again: {e}"
            except assemble.MissingFootage as e:
                why = f"Shot {e.shots[0] + 1}'s footage file is no longer on this PC. Move that shot to other footage, then render again."
            except assemble.AssembleError as e:
                why = str(e)
            except EngineStopping:
                return
            except JobCancelled:
                pass
            except Exception:
                log.exception("rendering job %s again crashed", job_id)
                why = "It stopped unexpectedly. Details are in the engine log."
            with self.cond:
                self._rerendering.discard(job_id)
                if self.store.job_state(job_id) == (7, "working"):
                    with self.store.tx():
                        if done:
                            self.store.update_job(job_id, stage=8, status="waiting", progress=100, note="", video=done["video"], rendered=done["rendered"], qc=done.get("qc"))
                            self.store.add_history(job_id, "Rendered again: " + self.render_line(done["result"]))
                            if done.get("qc"):
                                self.store.add_history(job_id, qc.line(done["qc"]))
                        else:
                            self.store.update_job(job_id, stage=8, status="waiting", progress=100, note=f"The video was not rendered again. {why}")
                            self.store.add_history(job_id, f"The video was not rendered again: {why}")
                self._changed()
            self._tidy_removed(job_id)  # nothing to do unless the job was removed while it rendered
        except EngineStopping:
            return

    def _rerender_progress(self, job_id: int, pct: float) -> None:
        """Show how far a re-render has got (10 to 95: the sound mix comes before, the checks after)."""
        try:
            with self.cond:
                if job_id in self._rerendering and self.store.job_state(job_id) == (7, "working"):
                    self.store.update_job(job_id, progress=round(10 + 0.85 * pct, 1))
                    self._changed()
        except EngineStopping:
            pass

    def _editable(self, job_id: int) -> dict[str, Any]:
        """The job, if it can be edited now. Call with the lock held. ApiError(409) says why not."""
        j = self._require_job(job_id)
        state = self._edit_state(j)
        if not state["can_edit"]:
            raise ApiError(409, state["why"])
        return j

    def save_edit(self, job_id: int, body: Any) -> dict[str, Any]:
        """Check and save an edit plan. Renders nothing."""
        with self.cond:
            j = self._editable(job_id)
            seconds = float(j["shots"][-1]["end"]) if j["shots"] else float(j["video"].get("seconds") or 0.0)
            sounds_dir, music_dir = self.sounds_dir, self.music_dir
        with self._procs.owner():  # the folders are looked at with the lock released: a pack can be thousands of files
            plan = edit.clean(body, seconds, lambda sid: self.sfx.has_sound(sid, sounds_dir),
                              lambda tid: (self.sfx.track(tid, music_dir) or {}).get("seconds"), shots=len(j["shots"]) or None)
        with self.cond:
            self._editable(job_id)
            with self.store.tx():
                self.store.update_job(job_id, edit=plan)
                self.store.add_history(job_id, "Edit saved", skip_if_same_as_last=True)
            self._changed()
            return self._detail_locked(self.store.job(job_id))  # type: ignore[arg-type]

    def _shot_and_table(self, job_id: int, shot: int) -> tuple[dict[str, Any], dict[str, Any]]:
        j = self._require_job(job_id)
        if not 0 <= shot < len(j["shots"]):
            raise ApiError(404, f"That job has no shot {shot}.")
        if not j["sources"]:
            raise ApiError(409, OLD_JOB if j["video"] else "This Short has no footage yet.")
        return j, j["sources"]

    def shot_options(self, job_id: int, shot: int) -> dict[str, Any]:
        """Every place a shot could be moved to (places.options). The clips of the user's own footage already made
        for the shot's game are among them: they join the job's table of sources here, the first time they are asked for.
        `own` says whether a fresh stretch of own footage can be cut for this shot (own_shot): {"game", "left"} or None."""
        with self.cond:
            j, table = self._shot_and_table(job_id, shot)
            folder = self.own_dir
        s, cache = j["shots"][shot], self.data_dir / "footage"
        name = str(s.get("subject") or s.get("game") or "")
        idx = own.find(folder, name) if name and not s.get("clip") else None
        if idx:
            more = [own.row(c, name) for c in own.saved(idx, cache, {r["file"] for r in table["sources"]})]
            if more:
                with self.cond:
                    now = self._require_job(job_id)
                    if now["sources"] == table and now["shots"] == j["shots"]:
                        table = dict(table, sources=list(table["sources"]) + more)
                        self.store.update_job(job_id, sources=table)
        got = places.options(j["shots"], shot, table, cache)
        if idx:
            shown = {Path(str(o.get("file"))).name for o in j["shots"] if o.get("file")}
            got["own"] = {"game": idx["game"], "left": sum(1 for st in idx["stretches"] if st["name"] not in shown and st["end"] - st["start"] >= s["end"] - s["start"] + 0.5)}
        else:
            got["own"] = None
        return got

    def own_info(self, job_id: int) -> dict[str, Any]:
        """For the Start again window: the games this Short is about, and whether own footage of each is indexed:
        {"percent": the setting in force (None = automatic), "any": whether any index was found at all, "games": [{"name", "indexed", "stretches"}]}."""
        with self.cond:
            j = self._require_job(job_id)
            folder, percent = self.own_dir, self.own_percent
        names = [sub["name"] for sub in footage.subjects_of(j["shots"], "") if sub["kind"] == "game" and sub["name"]]
        found = {n: own.find(folder, n) for n in names}
        return {"percent": percent, "any": bool(own.games(folder)), "brief": links.stored(j.get("brief")), "games": [{"name": n, "indexed": bool(found[n]), "stretches": len(found[n]["stretches"]) if found[n] else 0} for n in names]}

    def own_shot(self, job_id: int, shot: int) -> dict[str, Any]:
        """Put a shot on a stretch of the user's own footage of its game that no shot of this Short shows: the least
        used one first, cut out now if it never was (a few seconds). Renders nothing."""
        with self.cond:
            j = self._editable(job_id)
            j, table = self._shot_and_table(job_id, shot)
            folder = self.own_dir
        s, cache = j["shots"][shot], self.data_dir / "footage"
        if s.get("clip"):
            raise ApiError(400, places.CLIP_STAYS)
        name = str(s.get("subject") or s.get("game") or "")
        idx = own.find(folder, name) if name else None
        if not idx:
            raise ApiError(409, f"None of your own footage is indexed for \"{name}\" yet." if name else "This shot is about no game, so there is no footage of your own for it.")
        need = s["end"] - s["start"]
        notes: list[str] = []
        with self._procs.owner(job_id):
            got = own.take(idx, 1, notes.append, cache=cache, avoid={Path(str(o.get("file"))).name for o in j["shots"] if o.get("file")}, need=need,
                           asked=[f"{s.get('words') or ''} {s.get('what') or ''}"])
        if not got:
            raise ApiError(409, notes[-1] if notes else f"Every stretch of your own {idx['game']} footage long enough for this shot is already in this Short.")
        with self.cond:
            now = self._editable(job_id)
            if now["shots"] != j["shots"]:
                raise ApiError(409, "The shots changed while that was being checked. Try again.")
            table = now["sources"]
            rows = list(table["sources"])
            k = next((n for n, r in enumerate(rows) if r["file"] == got[0]["file"]), None)
            if k is None:
                rows.append(own.row(got[0], name))
                k = len(rows) - 1
            table = dict(table, sources=rows)
            at = footage._seat(rows[k], rows[k]["seconds"] / 2, need, []) or next(iter(footage.seats(rows[k], need)), None)
            try:
                if at is None:
                    raise places.MoveError("That stretch turned out too short for this shot. Try again for another.")
                moved = places.move(now["shots"], shot, table, k, at, cache)
            except places.MoveError as e:
                raise ApiError(409, str(e)) from None
            with self.store.tx():
                self.store.update_job(job_id, shots=now["shots"][:shot] + [moved] + now["shots"][shot + 1:], sources=table)
                self.store.add_history(job_id, f"Shot {shot + 1} put on your own footage: {moved['source'][:70]}")
            self._changed()
            detail = self._detail_locked(self.store.job(job_id))  # type: ignore[arg-type]
        try:
            own.mark(idx, [got[0]["file"]], job_id)
        except OSError:
            pass
        return detail

    def move_shot(self, job_id: int, shot: int, src: Any, at: Any, slide: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Put a shot on other footage, or nudge it along the footage it has. Renders nothing.
        `slide` = {"focus_x": n or None} also slides its picture across the footage (places.slide); with `src` and
        `at` both None it only does that, and the shot stays on the footage it has."""
        with self.cond:
            j = self._editable(job_id)
            j, table = self._shot_and_table(job_id, shot)
        try:
            only_slide = slide is not None and src is None and at is None
            moved = j["shots"][shot] if only_slide else places.move(j["shots"], shot, table, src, at, self.data_dir / "footage")
            if slide is not None:
                moved = places.slide(j["shots"][:shot] + [moved] + j["shots"][shot + 1:], shot, table, slide.get("focus_x"))
        except places.MoveError as e:
            raise ApiError(400, str(e)) from None
        with self.cond:
            now = self._editable(job_id)
            if now["shots"] != j["shots"]:
                raise ApiError(409, "The shots changed while that was being checked. Try again.")
            plan = now["shots"][:shot] + [moved] + now["shots"][shot + 1:]
            with self.store.tx():
                self.store.update_job(job_id, shots=plan)
                if only_slide:
                    where = moved.get("focus_x")
                    self.store.add_history(job_id, f"Shot {shot + 1}'s picture slid " + ("back to the middle" if where is None else f"to {round(where * 100)}% across its footage"), skip_if_same_as_last=True)
                else:
                    self.store.add_history(job_id, f"Shot {shot + 1} moved to {moved['at']:g} s of {moved['source'][:60]}")
            self._changed()
            return self._detail_locked(self.store.job(job_id))  # type: ignore[arg-type]

    def source_frame(self, job_id: int, src: Any, at: Any, fx: Any = None) -> Path:
        """A thumbnail of one of the job's sources at a moment (places.frame), kept under `<data>\\frames`."""
        with self.cond:
            j = self._require_job(job_id)
        rows = (j["sources"] or {}).get("sources") or []
        try:
            k, when = int(src), float(at)
        except (TypeError, ValueError):
            raise ApiError(400, "A frame needs src (a source number) and at (seconds).") from None
        if not 0 <= k < len(rows) or not 0 <= when < 86400:
            raise ApiError(404, "That job has no such footage.")
        try:
            focus = None if fx in (None, "") else round(min(1.0, max(0.0, float(fx))), 2)   # to the hundredth: a slider must not fill the folder
        except (TypeError, ValueError):
            raise ApiError(400, "fx (where the picture is slid to) is a number from 0 to 1.") from None
        if focus is not None and focus != focus:
            raise ApiError(400, "fx (where the picture is slid to) is a number from 0 to 1.")
        with self._frames, self._procs.owner(job_id):
            try:
                return places.frame(rows[k], when, self.data_dir / "frames", focus)
            except footage.FootageError as e:
                raise ApiError(404, str(e)) from None
            finally:
                self._frames_seen()

    def _frames_seen(self) -> None:
        """Count a thumbnail served and, every FRAMES_TIDY_EVERY of them, tidy their folder."""
        with self.cond:
            self._frames_served += 1
            if self._frames_served >= FRAMES_TIDY_EVERY:
                self._tidy_frames()

    def _tidy_frames(self) -> None:
        """Keep `<data>\\frames` inside its bounds (places.trim_frames) on a side thread: reading a folder of
        thousands of files is never done under the engine's lock. Call with the lock held."""
        if self._frames_tidying or self._stopping:
            return
        self._frames_tidying, self._frames_served = True, 0

        def tidy() -> None:
            try:
                gone = places.trim_frames(self.data_dir / "frames")
                if gone:
                    log.info("thumbnails: %s old ones deleted", gone)
            except Exception:
                log.exception("tidying the thumbnails folder crashed")
            finally:
                self._frames_tidying = False

        self._threads = [t for t in self._threads if t.is_alive()]
        t = threading.Thread(target=tidy, name="frames-tidy", daemon=True)
        self._threads.append(t)
        t.start()

    def job_plate(self, job_id: int) -> Path:
        with self.cond:
            j = self._require_job(job_id)
        # The last plate made is served even after a shot has moved: the editor keeps showing it, marked as old for
        # the moved shots (`moved` in the detail), until the next render makes a new one.
        rel = ((j["rendered"] if j["video"] else None) or {}).get("plate")
        if rel:
            p = self._data_file(rel)
            if p:
                return p
        raise ApiError(404, "That job has no preview video yet.")

    def sounds_list(self) -> dict[str, Any]:
        """The sound library for the interface. A sound of the user's that was never measured is listed at once and
        measured on a side thread, which this starts."""
        with self.cond:
            folder = self.sounds_dir
        with self._procs.owner():
            got = self.sfx.sounds(folder)
        with self.cond:
            if got["pending"] and not self._measuring and not self._stopping:
                self._measuring = True
                self._threads = [t for t in self._threads if t.is_alive()]
                t = threading.Thread(target=self._measure_sounds, name="sounds", daemon=True)
                self._threads.append(t)
                t.start()
        return got

    def _measure_sounds(self) -> None:
        try:
            with self._procs.owner():
                self.sfx.measure_pending(lambda: self._stopping)
        except EngineStopping:
            pass
        except Exception:
            log.exception("measuring the sound folder crashed")
        finally:
            self.sfx.save()
            self._measuring = False

    def sound_file(self, sid: Any) -> Path:
        with self.cond:
            folder = self.sounds_dir
        with self._procs.owner():
            s = self.sfx.sound(sid, folder) if isinstance(sid, str) and sid else None
        if s is None:
            raise ApiError(404, "There is no sound with that id.")
        return s["path"]

    def music_list(self) -> dict[str, Any]:
        with self.cond:
            folder = self.music_dir
        with self._procs.owner():
            return self.sfx.music(folder)

    def music_file(self, tid: Any) -> Path:
        with self.cond:
            folder = self.music_dir
        with self._procs.owner():
            t = self.sfx.track(tid, folder) if isinstance(tid, str) and tid else None
        if t is None:
            raise ApiError(404, "There is no track with that id.")
        return t["path"]

    # -- the editor's Voice tab -------------------------------------------------------------------
    def revoice_chunk(self, job_id: int, idx: int, text: Any = None) -> dict[str, Any]:
        """The editor's Voice tab: one clip said again, with new words when `text` differs from what it says now.
        The new words are only kept once their take is in (`_buy_take`); a take that fails leaves the clip as it
        was. The video does not change here: the next render joins the track again and fits the Short to it
        (`_fit_to_voice`). Costs what a regeneration costs."""
        if text is not None and not isinstance(text, str):
            raise ApiError(400, "text must be a string.")
        with self.cond:
            j = self._editable(job_id)
            c = self.store.chunk(job_id, idx)
            if c is None:
                raise ApiError(404, f"That job has no clip {idx + 1}.")
            new = " ".join((c["text"] if text is None else text).split())
            if not new:
                raise ApiError(400, "Write what the clip should say.")
            if len(new.split()) > voice.MAX_CHUNK_WORDS:
                raise ApiError(400, f"A voice clip can be {voice.MAX_CHUNK_WORDS} words at most. This is {len(new.split())}. Shorten it.")
            if new != c["text"]:
                self._new_text[(job_id, idx)] = new
            try:
                with self.store.tx():
                    self._do_regen_chunk(j, idx)
            except BaseException:
                self._new_text.pop((job_id, idx), None)
                raise
            self._changed()
            return self._detail_locked(self.store.job(job_id))  # type: ignore[arg-type]

    def use_take(self, job_id: int, idx: int, take: Any) -> dict[str, Any]:
        """The editor's Voice tab: put an earlier take of a clip back, with the words it says. The take it replaces
        is kept in its place, so going back and forth is free. The video changes at the next render, as after a
        regeneration."""
        if isinstance(take, bool) or not isinstance(take, int):
            raise ApiError(400, "take must be the number of an earlier take.")
        with self.cond:
            j = self._editable(job_id)
            c = self.store.chunk(job_id, idx)
            if c is None:
                raise ApiError(404, f"That job has no clip {idx + 1}.")
            if (job_id, idx) in self._buying or c["status"] != "ready":
                raise ApiError(409, "That clip is still being generated.")
            earlier, now = self.store.chunk_takes(job_id, idx), self.store.chunk_row(job_id, idx) or {}
            back = next((t for t in earlier if int(t["take"]) == take), None)
            if back is None or not self._data_file(str(back.get("file") or "")):
                raise ApiError(404, f"Take {take} of clip {idx + 1} is no longer kept.")
            kept = [t for t in earlier if t is not back] + ([now] if now.get("file") else [])
            with self.store.tx():
                self.store.update_chunk(job_id, idx, take=back["take"], text=back["text"], seconds=back.get("seconds"), file=back["file"],
                                        trimmed=back.get("trimmed"), voice=back.get("voice"), note=back.get("note") or "",
                                        takes=json.dumps(kept[-KEPT_TAKES:]))   # the one last replaced is last
                if back["text"] != c["text"] and (j["script"] or "").count(c["text"]) == 1:
                    self.store.update_job(job_id, script=j["script"].replace(c["text"], back["text"]))
                self.store.add_history(job_id, f"Clip {idx + 1} back on take {take}" + (f": {back['text'][:200]}" if back["text"] != c["text"] else ""))
            self._changed()
            return self._detail_locked(self.store.job(job_id))  # type: ignore[arg-type]

    # -- the editor: where a shot change is, and one shot made two -----------------------------------
    @staticmethod
    def _shot_time(t: Any) -> float:
        if isinstance(t, bool) or not isinstance(t, (int, float)) or t != t or not 0 <= t < 86400:
            raise ApiError(400, "t must be a time in the video, in seconds.")
        return round(float(t), 3)

    @staticmethod
    def _stretch(rows: list[dict[str, Any]], shot: dict[str, Any]) -> Optional[tuple[float, float]]:
        """The clear stretch of footage a shot is on (start, end in its source), or None when that is not known."""
        src, at = shot.get("src"), shot.get("at")
        if isinstance(src, bool) or not isinstance(src, int) or not 0 <= src < len(rows) or not isinstance(at, (int, float)):
            return None
        row = rows[src]
        try:
            run = next(((x, y) for x, y in footage.runs(row) if x - 0.011 <= at < y), None)
        except (KeyError, TypeError, ValueError):
            run = None
        return run or (0.0, float(row.get("seconds") or 0.0) or 86400.0)

    def trim_shot(self, job_id: int, shot: int, t: Any) -> dict[str, Any]:
        """Move the change into shot `shot` (counted from 0) to `t`: the shot before it ends there and this one
        starts there. The picture of the shot that starts keeps its place against the voice (it simply starts
        earlier or later in its footage) for as far as its footage goes. Renders nothing."""
        t = self._shot_time(t)
        with self.cond:
            j = self._editable(job_id)
            j, table = self._shot_and_table(job_id, shot)
            shots = j["shots"]
            if shot < 1:
                raise ApiError(400, "The first shot starts where the Short starts.")
            a, b = shots[shot - 1], shots[shot]
            if a.get("clip") or b.get("clip"):
                raise ApiError(409, "A played clip keeps its own length: its picture and its sound belong together.")
            if not a["start"] + MIN_SHOT - 1e-6 <= t <= b["end"] - MIN_SHOT + 1e-6:
                raise ApiError(400, f"Both shots must stay at least {MIN_SHOT:g} s long.")
            rows = table.get("sources") or []
            new_a, new_b, d = dict(a, end=t), dict(b, start=t), t - float(b["start"])
            run_a, run_b = self._stretch(rows, a), self._stretch(rows, b)
            if run_a and d > 0:   # the shot before got longer: it needs that much more of its footage
                need = t - float(a["start"])
                if run_a[1] - run_a[0] + 0.011 < need:
                    raise ApiError(409, f"Shot {shot} cannot be that long: its stretch of footage is {run_a[1] - run_a[0]:.1f} s. Swap its footage first, or move the change less far.")
                if float(a["at"]) + need > run_a[1] + 0.011:
                    new_a["at"] = round(max(run_a[0], run_a[1] - need), 3)
            if run_b and isinstance(b.get("at"), (int, float)):
                new_b["at"] = round(min(max(run_b[0], float(b["at"]) + d), max(run_b[0], run_b[1] - (float(b["end"]) - t))), 3)
            plan = shots[:shot - 1] + [new_a, new_b] + shots[shot + 1:]
            with self.store.tx():
                self.store.update_job(job_id, shots=plan)
                self.store.add_history(job_id, f"The change to shot {shot + 1} moved to {t:g} s", skip_if_same_as_last=True)
            self._changed()
            return self._detail_locked(self.store.job(job_id))  # type: ignore[arg-type]

    def split_shot(self, job_id: int, shot: int, t: Any) -> dict[str, Any]:
        """Make two shots of one, at `t`. Both show what the one showed, so nothing changes in the picture until one
        of them is given other footage. Transitions on later shot changes move along. Renders nothing."""
        t = self._shot_time(t)
        with self.cond:
            j = self._editable(job_id)
            j, _table = self._shot_and_table(job_id, shot)
            shots = j["shots"]
            a = shots[shot]
            if a.get("clip"):
                raise ApiError(409, "A played clip is one piece: its picture and its sound belong together.")
            if not a["start"] + MIN_SHOT - 1e-6 <= t <= a["end"] - MIN_SHOT + 1e-6:
                raise ApiError(400, f"Both halves must be at least {MIN_SHOT:g} s long. Put the playhead further inside the shot.")
            second = dict(a, start=t)
            if isinstance(a.get("at"), (int, float)):
                second["at"] = round(float(a["at"]) + (t - float(a["start"])), 3)
            plan = shots[:shot] + [dict(a, end=t), second] + shots[shot + 1:]
            fields: dict[str, Any] = {"shots": plan}
            if j["edit"] and (j["edit"].get("transitions") or []):
                fields["edit"] = dict(j["edit"], transitions=[dict(x, cut=x["cut"] + 1) if x["cut"] > shot else x for x in j["edit"]["transitions"]])
            with self.store.tx():
                self.store.update_job(job_id, **fields)
                self.store.add_history(job_id, f"Shot {shot + 1} split in two at {t:g} s")
            self._changed()
            return self._detail_locked(self.store.job(job_id))  # type: ignore[arg-type]

    def _voice_stale(self, j: dict[str, Any]) -> bool:
        """Whether a take was changed since the voice track was joined: the video still has the old one."""
        m = j["master"] or {}
        return bool(m.get("takes")) and m["takes"] != [c["take"] for c in self.store.chunks(j["id"])]

    def _fit_to_voice(self, job_id: int) -> str:
        """Before a render at Review: when a take was changed since the track was joined, join the track again and
        move the shots, the sounds and the zooms onto it (retime.py). The footage each shot shows is kept, so the
        user's shot changes are too. Returns a history line, "" when the track was up to date.
        Raises master.MasterError and AssembleError in plain words, JobCancelled when the job has gone."""
        with self.cond:
            j = self.store.job(job_id)
            if j is None:
                raise JobCancelled()
            if not self._voice_stale(j):
                return ""
            if any(c["status"] != "ready" for c in self.store.chunks(job_id)):
                raise assemble.AssembleError("A voice clip is still being generated. Render again when it is ready.", retry=False)
            old = j["master"] or {}
        m = self.build_master(job_id)
        if m is None:
            raise JobCancelled()
        at = retime.warp(old.get("chunks") or [], m["chunks"], float(old.get("seconds") or 0.0), float(m["seconds"]))
        shots, tight = retime.shots(j["shots"], at, float(m["seconds"]), (j["sources"] or {}).get("sources") or [])
        line = f"Voice changed: the track is now {m['seconds']} s (was {old.get('seconds')} s). The shots, captions, sounds and zooms were moved to fit"
        if tight:
            line += f". Shot {', '.join(str(i + 1) for i in tight[:6])} got longer than its stretch of footage: look at {'it' if len(tight) == 1 else 'them'} in the editor"
        with self.cond:
            with self.store.tx():
                if not self.store.update_job(job_id, shots=shots, edit=retime.plan(j["edit"], at, float(m["seconds"])) if j["edit"] else None):
                    raise JobCancelled()
                self.store.add_history(job_id, line)
            self._changed()
        return line

    # -- chunk regeneration -----------------------------------------------------------------------
    def _spawn_regen(self, job_id: int, idx: int) -> None:
        self._threads = [t for t in self._threads if t.is_alive()]
        t = threading.Thread(target=self._regen, args=(job_id, idx), name=f"regen-{job_id}-{idx}", daemon=True)
        self._threads.append(t)
        t.start()

    def _regen(self, job_id: int, idx: int) -> None:
        try:
            with self._procs.owner(job_id):
                with self.cond:
                    j = self.store.job(job_id)
                if j is not None and j["breakdown"]:
                    return self._regen_real(job_id, idx)
                self._regen_pretend(job_id, idx)
        except EngineStopping:
            return
        finally:
            self._new_text.pop((job_id, idx), None)
            self._release_chunk((job_id, idx))  # only now, with the chunk's status settled, may anyone else buy it

    def _regen_real(self, job_id: int, idx: int) -> None:
        """A new paid take of one chunk. On failure the previous take stays in place and the reason goes on the chunk."""
        try:
            with self.cond:
                self.store.update_chunk(job_id, idx, progress=30)
                self._changed()
            try:
                r = self.voice_take(job_id, idx, regen=True)
            except voice.VoiceError as e:
                with self.cond:
                    if self._chunk_back(job_id, idx, str(e)):
                        self.store.add_history(job_id, f"Chunk {idx + 1} was not regenerated: {e}")
                    self._changed()
                return
            if r is not None:
                with self.cond:
                    self.store.add_history(job_id, f"Chunk {idx + 1} ready (take {r['take']}), {r['credits']:g} credits")
                    self._changed()
        except (EngineStopping, JobCancelled):
            return
        except Exception:
            log.exception("regenerating chunk %s of job %s crashed", idx, job_id)
            try:
                with self.cond:
                    self._chunk_back(job_id, idx, "The new take failed unexpectedly. Details are in the engine log.")
                    self._changed()
            except EngineStopping:
                pass

    def _chunk_back(self, job_id: int, idx: int, note: str) -> bool:
        """A regeneration failed: the chunk goes back to the take it had (pending if it had none), with the reason."""
        had = bool(self.store.chunk_file(job_id, idx))
        return self.store.update_chunk(job_id, idx, status="ready" if had else "pending", progress=100 if had else 0, note=note)

    def _regen_pretend(self, job_id: int, idx: int) -> None:
        steps = 6
        try:
            for k in range(1, steps + 1):
                self.sleep(REGEN_SECONDS / steps)
                with self.cond:
                    if k < steps:
                        ok = self.store.update_chunk(job_id, idx, progress=round(100.0 * k / steps, 1))
                    else:
                        c = self.store.chunk(job_id, idx)
                        ok = c is not None and self.store.update_chunk(job_id, idx, status="ready", progress=100, take=c["take"] + 1)
                        if ok:
                            self.store.add_history(job_id, f"Chunk {idx + 1} ready (take {c['take'] + 1})")  # type: ignore[index]
                    if not ok:
                        return  # the job was removed
                    self._changed()
        except EngineStopping:
            return
