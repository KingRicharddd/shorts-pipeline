"""Problem reports: one Markdown file per job that got stuck, written so that someone with no other context (a
later debugging session, an AI coding assistant) can understand the failure and reproduce it from the file alone.

The engine gathers the facts (`Engine._report_facts`) and `build` lays them out: a plain summary, versions, the job,
every failed try with what the stage did (the model calls with what was sent and the RAW reply, the programs that
ended badly with the end of what they printed, the facts the worker noted), the stage's inputs, the job's history,
the settings in force and the engine's own log lines about the job. Nothing is run again to make a report: what a
try did was kept when it failed (trace.py).

No secret is ever written. The engine holds none of them in the first place (the OpenRouter key is read at the
moment of a call, the Higgsfield sign-in is the tool's own, the app's token stays in the HTTP layer); `scrub` is a
second net over the finished text for anything that looks like one. Paths are written in full, the Windows account
name included: the reader needs them to find the files, and taking the name out of every path reliably is not cheap.
"""
from __future__ import annotations

import collections
import logging
import os
import platform
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

from . import __version__, footage, procs, rewrite, voice

KEEP = 200             # reports kept in the folder; the oldest beyond that are deleted
LOG_LINES = 200        # of the engine log, about the job
LOG_KEPT = 3000        # log lines the engine remembers for this
VERSIONS_FOR = 600.0   # seconds the looked-up program versions are reused
NAME = re.compile(r"\d{4}-\d{2}-\d{2} \d{6} job \d+ .*\.md")  # a report this module wrote; nothing else is ever deleted

# Where the code of each stage is, and how to run just that stage again. For the reader who has never seen the project.
STAGE_HELP: dict[str, dict[str, str]] = {
    "breakdown": {
        "code": "`engine/breakdown.py`: `ask_model` sends `PROMPT` and the Short's link to the model, `read` turns the raw reply into a breakdown (how times are read is there), `problems` runs the checks. The worker is `make_breakdown` in `engine/stages.py`.",
        "again": "from engine import breakdown; r = breakdown.run(VIDEO_ID, MODEL); print(r['problems'], r['notes'])   # one paid call, about a cent",
        "free": "from engine import breakdown; b, notes = breakdown.read(RAW_REPLY_TEXT, REAL_SECONDS); print(notes, breakdown.problems(b, REAL_SECONDS))   # a raw reply from this file, no call",
    },
    "script": {
        "code": "`engine/rewrite.py`: `messages` builds the request from the stored breakdown, `parse` reads the reply, `problems` runs the checks (beat count, lengths, match to source, banned forms). The worker is `make_script` in `engine/stages.py`.",
        "again": "from engine import rewrite; r = rewrite.run(BREAKDOWN, MODEL); print(r['problems'], r['match'])   # one paid call, a few cents; BREAKDOWN is jobs.breakdown in pipeline.db",
        "free": "from engine import rewrite; beats = rewrite.parse(RAW_REPLY_TEXT); print(rewrite.problems(beats, rewrite.source_beats(BREAKDOWN), BREAKDOWN['creator_tics']))",
    },
    "voice": {
        "code": "`engine/voice.py`: `take` quotes, checks the limits, buys and checks one take through the Higgsfield program (`Higgsfield._run`), or makes it free with the local clone (`engine/localvoice.py`: `LocalVoice.generate` asks the worker `engine/qwen_worker.py`, then checks the take and has `engine/whisper_worker.py` listen to it). `Engine.voice_take` in `engine/scheduler.py` is the one place takes are made; the worker is `real_voice` in `engine/stages.py`.",
        "again": "The local clone is free: Retry costs nothing. With the Higgsfield voice, buying a take costs credits: do not run it to test. `higgsfield account status --json` and `higgsfield generate cost elevenlabs_v4_turbo ... --json` are free and show whether the tool, the sign-in and the price are in order.",
        "free": "",
    },
    "master": {
        "code": "`engine/master.py`: `build` trims and joins the takes and levels the track with ffmpeg. The worker is `real_master` in `engine/stages.py`.",
        "again": "from engine import master; print(master.build([TAKE_FILES...], OUT_WAV, 0.25))   # free, runs ffmpeg on this PC",
        "free": "",
    },
    "shots": {
        "code": "`engine/shots.py`: `grid` times the shots in code, `plan` asks the model what each is about, `parse` and `settle` check and tidy the answer. The worker is `shots_worker` in `engine/stages.py`.",
        "again": "from engine import shots; print(shots.build(TITLE, MASTER['chunks'], CHUNK_TEXTS, MASTER['seconds'], MODEL))   # one paid call, well under a cent",
        "free": "from engine import shots; print(shots.parse(RAW_REPLY_TEXT, NUMBER_OF_SHOTS))",
    },
    "footage": {
        "code": "`engine/footage.py`: `find_sources` looks in the library, then searches YouTube with yt-dlp (`search`), lets a model pick (`choose`) and downloads (`download`); `fill_by_subject` places the shots. `engine/match.py` matches scenes to words and can never fail a job. The worker is `footage_worker` in `engine/stages.py`.",
        "again": "from engine import footage; print(footage.search('GAME official trailer'))   # free; the paid part is one cheap model call per subject",
        "free": "",
    },
    "assemble": {
        "code": "`engine/assemble.py`: `render` builds the ffmpeg command and its filter graph (written to `video.graph` in the render's work folder, which is deleted afterwards: a failed run's graph is kept under that try below). `Engine.render_job` in `engine/scheduler.py` calls it; the worker is `real_assemble` in `engine/stages.py`.",
        "again": "Press Retry on the job, or call `Engine.render_job(job_id)`: free, runs ffmpeg on this PC.",
        "free": "",
    },
}


class LogRing(logging.Handler):
    """Remembers the engine's last log lines, so a report can quote the ones about its job. The log file itself
    belongs to the app shell and the engine does not know where it is."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lines: collections.deque[tuple[str, str]] = collections.deque(maxlen=LOG_KEPT)  # (thread name, line)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s [%(threadName)s]: %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.lines.append((record.threadName or "", self.format(record)))
        except Exception:  # a log line that cannot be kept is never worth an error
            pass

    def about(self, job_id: int) -> list[str]:
        """The lines written by the job's own threads, the ones that name it, and every warning or error."""
        named = re.compile(rf"\bjob[ -]{job_id}\b|/api/jobs/{job_id}\b")
        mine = (f"job-{job_id}-", f"rerender-{job_id}", f"regen-{job_id}-", f"remaster-{job_id}")
        return [line for thread, line in list(self.lines)
                if thread.startswith(mine) or named.search(line) or " WARNING " in line or " ERROR " in line][-LOG_LINES:]


_ring: Optional[LogRing] = None
_ring_lock = threading.Lock()


def log_ring() -> LogRing:
    """The one ring, attached to the engine's logger the first time it is asked for."""
    global _ring
    with _ring_lock:
        if _ring is None:
            _ring = LogRing()
            logging.getLogger("engine").addHandler(_ring)
        return _ring


def scrub(text: str) -> str:
    """Mask anything that looks like a secret. A second net: none should be in the text to begin with."""
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if len(key) >= 8:
        text = text.replace(key, "<hidden key>")
    text = re.sub(r"token=[^&\s\"'<>)]*", "token=<hidden>", text)
    text = re.sub(r"(?i)\b(authorization|x-token|api[-_ ]?key)(\"?\s*[:=]\s*\"?)(bearer\s+)?[^\s\"',}]+", r"\1\2<hidden>", text)
    text = re.sub(r"(?i)\bbearer\s+[a-z0-9._~+/=-]{8,}", "Bearer <hidden>", text)
    return re.sub(r"\bsk-[A-Za-z0-9_-]{16,}", "<hidden key>", text)


# -- versions -----------------------------------------------------------------------------------------
_versions: dict[str, Any] = {"at": 0.0, "found": {}}


def _first_line(args: list[str]) -> str:
    p = procs.run(args, capture_output=True, timeout=15, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return next((l.strip() for l in ((p.stdout or "") + "\n" + (p.stderr or "")).splitlines() if l.strip()), f"(printed nothing, code {p.returncode})")[:160]


def _app_version() -> str:
    for up in Path(__file__).resolve().parents[1:4]:
        try:
            m = re.search(r'"version"\s*:\s*"([^"]+)"', (up / "package.json").read_text(encoding="utf-8"))
            if m:
                return m.group(1)
        except OSError:
            continue
    return "not known to the engine (no package.json beside it)"


def versions() -> dict[str, str]:
    """The app, the engine, Windows, Python and each outside program as found on this PC. Best effort: a program
    that cannot be asked says so in its line and never stops a report."""
    if _versions["found"] and time.monotonic() - _versions["at"] < VERSIONS_FOR:
        return dict(_versions["found"])
    found = {"App": _app_version(), "Engine": __version__, "Windows": platform.platform(), "Python": sys.version.split()[0]}
    tools = [("ffmpeg", lambda: footage._tool("ffmpeg", "SHORTS_PIPELINE_FFMPEG"), "-version"),
             ("ffprobe", lambda: footage._tool("ffprobe", "SHORTS_PIPELINE_FFPROBE"), "-version"),
             ("yt-dlp", lambda: footage._tool("yt-dlp", "SHORTS_PIPELINE_YTDLP"), "--version"),
             ("Higgsfield tool", voice.find_program, "--version")]
    for name, where, flag in tools:
        try:
            exe = where()
            found[name] = f"{_first_line([exe, flag])}  ({exe})"
        except (footage.FootageError, voice.VoiceError) as e:
            found[name] = f"NOT FOUND: {e}"
        except Exception as e:  # must never stop a report
            found[name] = f"could not be asked ({type(e).__name__})"
    _versions.update(at=time.monotonic(), found=found)
    return dict(found)


# -- laying it out ------------------------------------------------------------------------------------
def _block(text: Any) -> str:
    """A text as a fenced block that nothing inside it can close."""
    s = str(text if text is not None else "").replace("\r\n", "\n").rstrip("\n")
    fence = "~~~~"
    while fence in s:
        fence += "~"
    return f"{fence}\n{s}\n{fence}\n"


def _one_line(text: Any, limit: int = 200) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[:limit] + "..."


def file_name(when: time.struct_time, job_id: int, stage_key: str, title: str) -> str:
    short = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", title).strip(" .")[:50].strip(" .") or "Short"
    return f"{time.strftime('%Y-%m-%d %H%M%S', when)} job {job_id} {stage_key} - {short}.md"


def _summary(d: dict[str, Any]) -> str:
    j, fails = d["job"], d["failures"]
    last = fails[-1] if fails else {"note": j.get("note") or "", "retry": True}
    head = (f"Job {j['id']} (\"{j['title']}\", from {j['channel']}) is stuck at the {d['stage_name']} stage (stage {j['stage']} of 8). "
            f"{d['stage_name']} was tried {len(fails)} time{'' if len(fails) == 1 else 's'} and failed each time. The last failure, as shown to the user: \"{last['note']}\" ")
    if not last["retry"]:
        return head + ("The engine did NOT try again by itself, because it classed this failure as one only the user can cure "
                       "(no credit, a sign-in that expired, a daily cap, a program or folder that is not there, nothing found to work with). "
                       "What to do is in that sentence; once it is done, the Retry button on the job runs the stage again with a fresh count of "
                       f"{d['max_tries']} tries. If the sentence is wrong about the cause, the tries below show what really happened.")
    same = len({f["note"] for f in fails}) == 1 and len(fails) > 1
    return head + (f"The engine classed each failure as worth trying again (a bad answer from a model, the network, a download or a program that failed), "
                   f"waited and retried by itself, and gave up after {len(fails)} tries. The Retry button on the job gives it a fresh {d['max_tries']} tries. "
                   + ("Every try failed with the same words, so this is probably not bad luck: look for a cause in the code, the prompt or the input "
                      "(the raw model replies and program output of each try are below, and \"Where to look\" names the code)."
                      if same else "The tries did not all fail the same way, so read each one below before deciding it is one cause."))


def _evidence(items: list[dict[str, Any]], shown: set[str]) -> list[str]:
    """What a stage did during one try, in order."""
    out: list[str] = []
    for it in items:
        at, kind = it.get("at", ""), it.get("kind")
        if kind == "model":
            cost = f", cost ${float(it.get('cost') or 0):.4f}" if "cost" in it else ""
            out.append(f"- `{at}` **Model call** to `{it.get('model')}`{cost}\n")
            sent = str(it.get("sent") or "")
            if sent in shown:
                out.append("  Sent (the user part of the request): the same text as in an earlier call in this report.\n")
            else:
                shown.add(sent)
                out.append("  Sent (the user part of the request; the system part, if any, is the stage's `PROMPT` in the code):\n\n" + _block(sent))
            if "error" in it:
                out.append(f"  The call failed: {it['error']}\n")
            else:
                out.append("  RAW reply, exactly as the model sent it:\n\n" + _block(it.get("reply")))
        elif kind == "program":
            out.append(f"- `{at}` **Program {it.get('how')}**\n\n  Command line:\n\n" + _block(it.get("command"))
                       + "  The end of what it printed:\n\n" + _block(it.get("printed") or "(nothing)"))
        else:
            value = str(it.get("value") if it.get("value") is not None else "")
            out.append(f"- `{at}` {it.get('what')}" + (f": {value}\n" if "\n" not in value and len(value) < 300 else "\n\n" + _block(value)))
    return out


def _inputs(d: dict[str, Any]) -> list[str]:
    """The inputs that matter for the stage that failed."""
    j, key, out = d["job"], d["stage_key"], []
    b = j.get("breakdown") or {}
    if key == "breakdown":
        out.append(f"- The Short: {d['url'] or '(no source Short on this job)'} (YouTube id `{j.get('video_id')}`).\n"
                   f"- Model: `{d['settings']['models'].get('breakdown')}`. The request is `breakdown.PROMPT` plus the Short's link; it is quoted under each try.\n"
                   "- The Short's real length is read from its YouTube page (`breakdown.video_seconds`) and is what the checks compare against; each try notes the figure it got.\n"
                   "- Three figures to hold side by side in each raw reply: `duration_seconds`, the last `end` in `transcript`, and the real length (\"Checks on reply\" under each try gives all three as the engine read them). "
                   "When two of them agree and one does not, the odd one was written in another unit or form, or read wrongly, rather than the model having watched a different video.\n")
    elif key == "script":
        src = rewrite.source_beats(b) if b else []
        out.append(f"- Model: `{d['settings']['models'].get('script')}`. Source: {len(src)} beats, {sum(len(rewrite.words(t)) for t in src)} words, real length {b.get('real_seconds')} s.\n"
                   f"- The creator's habits to strip (`tics`): {b.get('creator_tics') or []}\n- The source beats the rewrite is checked against:\n\n"
                   + _block("\n\n".join(f"[beat {i + 1}, {len(rewrite.words(t))} words] {t}" for i, t in enumerate(src)))
                   + "- The text in the script editor now:\n\n" + _block(j.get("script") or "(empty)"))
    elif key in ("voice", "master"):
        out.append(f"- Voice: {d['voice_label']} (setting `{d['settings'].get('voice')}`; voice files in `{d['settings'].get('clones_dir')}`, its python `{d['settings'].get('qwen_python')}`, "
                   f"the word check's python `{d['settings'].get('whisper_python')}`). Daily cap {d['settings']['credit_cap']:g} credits, {d['settings']['spent_today']:g} spent today; one take may cost at most {voice.CHUNK_CEILING:g}.\n- Chunks:\n\n"
                   + _block("\n".join(f"chunk {c['index'] + 1}: {c['status']}, take {c['take']}, {len(c['text'].split())} words, {c['seconds']} s, file {d['chunk_files'].get(c['index'])}"
                                      + (f", note: {c['note']}" if c.get("note") else "") + f"\n    {c['text']}" for c in d["chunks"]) or "(none yet)"))
        if key == "master":
            out.append(f"- The voice track on record: {j.get('master')}\n")
    elif key == "shots":
        m = j.get("master") or {}
        out.append(f"- Model: `{d['settings']['models'].get('shots')}`. Voice track: {m.get('seconds')} s, chunk timings {m.get('chunks')}.\n- The words of each chunk:\n\n"
                   + _block("\n".join(f"chunk {c['index'] + 1}: {c['text']}" for c in d["chunks"])))
    elif key in ("footage", "assemble"):
        shots = j.get("shots") or []
        if key == "footage":
            subs = footage.subjects_of(shots, j["title"]) if shots else []
            out.append(f"- Models: picking `{d['settings']['models'].get('footage')}`, matching `{d['settings']['models'].get('match')}`. Library folder: `{d['settings']['folders']['library']}`. Downloads go to `{d['data_dir']}\\footage`.\n"
                       "- Subjects of the shot plan and what YouTube is searched for (the results and any failed download are under each try):\n\n"
                       + _block("\n".join(f"\"{s['name']}\" ({s['kind']}), {s['seconds']:g} s on screen, shots {[i + 1 for i in s['shots']]}, searches: {footage.queries(s['name'], s['kind'], s['search'])}" for s in subs) or "(no shot plan)"))
        else:
            m = j.get("master") or {}
            out.append(f"- Voice track: `{d['data_dir']}\\{m.get('file')}` ({m.get('seconds')} s). Edit plan: {_one_line(j.get('edit') or 'none', 400)}\n"
                       f"- The render's work folder is `{d['data_dir']}\\video\\job{j['id']}\\short_work` and its filter graph `video.graph` in it; the folder is deleted when a render ends, so a failed render's graph and ffmpeg's command line are kept under that try.\n")
        out.append("- Shots:\n\n" + _block("\n".join(
            f"shot {i + 1}: {s.get('start')}-{s.get('end')} s, subject \"{s.get('subject') or s.get('game')}\", "
            + ("NO FOOTAGE" if s.get("missing") or not s.get("file") else f"file {s.get('file')} at {s.get('at')} s" + ("" if Path(str(s.get("file"))).is_file() else " (FILE IS NOT THERE)"))
            for i, s in enumerate(shots)) or "(no shots)"))
    return out


def build(d: dict[str, Any]) -> str:
    """The whole report as Markdown. `d` is what `Engine._report_facts` gathers; see there for its keys."""
    j, fails, key = d["job"], d["failures"], d["stage_key"]
    help_ = STAGE_HELP.get(key, {})
    out = [f"# Problem report: job {j['id']} stuck at {d['stage_name']}\n\n", _summary(d) + "\n\n",
           f"Written {d['written']} by the Shorts Pipeline engine. This file is meant to be enough on its own: the failure, its evidence and how to run that stage again are all below.\n\n",
           "## Where to look\n\n", f"- The code: {help_.get('code', 'see `engine/stages.py`')}\n"]
    known = {"VIDEO_ID": repr(j.get("video_id")), "MODEL": repr(d["settings"]["models"].get(key, "")), "TITLE": repr(j["title"])}
    fill = lambda text: re.sub("|".join(known), lambda m: known[m.group(0)], text)  # the job's own values in place of the placeholders
    if help_.get("again"):
        out.append("- To run just this stage again (from the app's `app` folder, with `python` 3.11):\n\n" + _block(fill(help_["again"])))
    if help_.get("free"):
        out.append("- To test a fix against this very failure without paying:\n\n" + _block(fill(help_["free"])))
    out.append(f"- How failures are handled: `Engine._failed` in `engine/scheduler.py` (tries, waits, `stuck`), `engine/errors.py` (`Failure.retry`: who decides whether a failure is retried), `engine/README.md` section \"When a stage fails\".\n\n")
    out.append("## Versions\n\n" + "".join(f"- {k}: {v}\n" for k, v in d["versions"].items()) + "\n")
    out.append("## The job\n\n" + "".join(f"- {k}: {v}\n" for k, v in (
        ("Id", j["id"]), ("Title", j["title"]), ("Channel", j["channel"]), ("Source Short", d["url"] or "none (a sample job)"),
        ("Found by", f"researching the topic \"{j['topic']}\"" if j.get("topic") else "the channel scan"),
        ("Views when found", j.get("views")), ("Stage", f"{j['stage']} ({d['stage_name']}), status `{j['status']}`"),
        ("Model cost so far", f"${float(j.get('cost') or 0):.4f}"), ("Higgsfield credits so far", f"{float(j.get('credits') or 0):g}"),
        ("First line of its history", d["history"][0]["at"] + " " + d["history"][0]["text"] if d["history"] else "none"),
        ("Tries of this stage", f"{len(fails)} failed, {d['max_tries']} allowed (waits before a retry: {', '.join(f'{w:g} s' for w in d['waits'])})"))) + "\n")
    out.append(f"## The failed tries ({len(fails)})\n\n")
    shown: set[str] = set()
    for n, f in enumerate(fails, 1):
        out.append(f"### Try {n}, failed {f['at']}\n\n- Reason shown to the user: {f['note']}\n"
                   f"- Raised as: `{f['kind']}`. Classed as: {'worth retrying' if f['retry'] else 'needs the user (not retried)'}.\n")
        out.append("- Traceback:\n\n" + _block(f["trace"]) if f["trace"] else "- Traceback: none. The stage stopped itself with the reason above (`ctx.fail`), it did not crash.\n")
        steps = _evidence(f["evidence"], shown)
        out.append("\nWhat the stage did during this try, in order:\n\n" + "".join(steps) + "\n" if steps else
                   "\nNothing was recorded during this try (no model call, no program that ended badly, no note from the worker).\n\n")
    out.append(f"## Inputs of the {d['stage_name']} stage\n\n" + "".join(_inputs(d)) + "\n")
    out.append("## The job's history (complete)\n\n" + _block("\n".join(f"{h['at']} {h['text']}" for h in d["history"])) + "\n")
    s = d["settings"]
    out.append("## Settings in force\n\n" + "".join(f"- {k}: {v}\n" for k, v in (
        ("Start switch", "on" if s["running"] else "off"), ("Parallel jobs", s["parallel"]),
        ("Approve scripts", "on (jobs wait at Script)" if s["approve_scripts"] else "off (jobs go straight from Script to Voice)"),
        ("Models", ", ".join(f"{k} = `{v}`" for k, v in s["models"].items())),
        ("Voice", f"daily cap {s['credit_cap']:g} credits, {s['spent_today']:g} spent today, ceiling {voice.CHUNK_CEILING:g} per take, Higgsfield balance {s['credits']}"),
        ("Pause between beats", f"{s['beat_pause']:g} s"), ("Data folder", f"`{d['data_dir']}` (the database is `pipeline.db` in it)"),
        *((f"Folder: {k}", f"`{v}`" if v else "not set") for k, v in s["folders"].items()))) + "\n")
    out.append(f"## Engine log, the last lines about this job\n\n" + (_block("\n".join(d["log"])) if d["log"] else "No lines about this job were in the engine's memory.\n") + "\n")
    about = ("## About this file\n\n- No key, token or password is in it: the engine never holds them where a report could reach, and anything shaped like one (`token=`, `Authorization`, `Bearer`, `sk-...`) is masked as a second net.\n"
               "- File paths are written in full, the Windows account name included, so the files can be found. Take it out by hand before sharing the file outside this PC.\n"
               f"- Long texts are cut and say so where they are cut (a prompt or reply at 20,000 characters, a program's output to its last 3,000). The folder keeps the newest {KEEP} reports.\n")
    return scrub("".join(out)) + about  # the note names the shapes that are masked, so it is added after the masking


def write(folder: Path, name: str, text: str) -> Path:
    """Save a report whole (written beside its name, then renamed) and keep the folder to its newest KEEP reports.
    Raises OSError when the folder cannot be written to."""
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / name
    part = folder / (name + ".part")
    try:
        part.write_text(text, encoding="utf-8", newline="\n")
        os.replace(part, target)
    except OSError:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    try:
        old = sorted((p for p in folder.iterdir() if p.is_file() and NAME.fullmatch(p.name)), key=lambda p: (p.stat().st_mtime, p.name))
        for p in old[:-KEEP]:
            p.unlink(missing_ok=True)
    except OSError:  # tidying is a nicety: the report itself is saved
        pass
    return target
