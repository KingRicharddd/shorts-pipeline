"""Stage definitions and the Phase 0 fake workers.

THE STAGE INTERFACE (what a later phase implements to replace a fake worker)

    def work(job: JobInfo, ctx: StageContext) -> None

* Called on its own thread, once per run of the stage, only after the scheduler has given the
  job a lane slot and set it `working`. Return normally = stage succeeded; the engine then moves
  the job on (or parks it `waiting` at a gate). Raise nothing to signal success.
* `ctx.progress(pct)` : persist 0..100 and notify the interface. It is also the pause point: it
  blocks while the Start switch is off, and raises `JobCancelled` if the job was removed (and
  `EngineStopping` on shutdown). Never swallow those two exceptions.
* `ctx.log(text)`     : add a timestamped history line.
* `ctx.fail(note, retry=..., cause=...)` : stop the stage with `note` (plain words, shown to the
  user). It raises, so code after it does not run. `retry` says whether the engine should try the
  stage again by itself (see "When a stage fails" in the README): True for what may pass next time
  (a bad model answer, the network, a download), False for what only the user can cure (no credit,
  a missing program or folder, nothing to work with). Pass the exception you caught as `cause` and
  its own `retry` is used (errors.Failure) and its traceback reaches the problem report. Any other
  exception is retried too, with a generic note and the traceback in the engine log.
* `ctx.keep(what, value)` : note a fact for the problem report (what was compared, which chunk
  failed). Model calls and programs that end badly are noted by themselves (trace.py).
* `ctx.last_try`      : True on the try after which the job is stuck. A worker that leaves something
  behind for the user to fix by hand does so on that try only.
* `ctx.sleep(s)`      : interruptible sleep (scaled by ENGINE_SPEED). Real workers rarely need it.
* `ctx.data`          : read and write what the stage produces (script, chunks, master, shots).
  Every call checks the job still exists.

A worker must be safe to run again from the top (retry, or a restart after a crash): look at what
`ctx.data` already holds and carry on rather than assuming a clean slate.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional

from . import assemble, audit, breakdown, clips, footage, framing, games, links, master, match, own, places, procs, qc, research, rewrite, shots, things, voice
from .errors import EngineStopping, JobCancelled, StageFailed
from .openrouter import ModelError
from .samples import REWRITES, SHOT_SOURCES, SHOT_WHAT, SRC_THIRD

if TYPE_CHECKING:  # pragma: no cover
    from .scheduler import StageContext


@dataclass(frozen=True)
class JobInfo:
    """Read-only snapshot handed to a worker when it starts."""
    id: int
    title: str
    channel: str
    multiple: float
    stage: int


@dataclass(frozen=True)
class Stage:
    id: int
    key: str
    name: str
    hint: str
    lane: str  # gpu | net | cpu | none
    gate: bool = False
    work: Optional[Callable[[JobInfo, "StageContext"], None]] = None

    def public(self) -> dict[str, Any]:
        return {"id": self.id, "key": self.key, "name": self.name, "hint": self.hint, "gate": self.gate, "lane": self.lane}


# -- helpers shared by the workers and the demo seed ----------------------------------------------
def split_chunks(script: str) -> list[str]:
    """Voice chunks: the script split on blank lines."""
    text = script.replace("\r\n", "\n").strip()
    return [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]


def make_master(job_id: int, words: int) -> dict[str, float]:
    """Pretend loudness measurement: about -14 LUFS, peak about -1.3, length from the word count."""
    return {
        "lufs": round(-14.0 + ((job_id % 3) - 1) * 0.1, 1),
        "peak": round(-1.3 - (job_id % 2) * 0.1, 1),
        "seconds": round(max(words / 3.0, 1.0), 1),
    }


def make_shots(job_id: int, seconds: float, footage_channel: str) -> list[dict[str, Any]]:
    """4 to 6 shots that tile 0..seconds. A third-party shot carries an on-screen credit."""
    n = 4 + job_id % 3
    weights = [1.0, 1.4, 0.9, 1.2, 1.0, 0.8][:n]
    total = sum(weights)
    shots: list[dict[str, Any]] = []
    start = 0.0
    acc = 0.0
    for i in range(n):
        acc += weights[i]
        end = round(seconds * acc / total, 1) if i < n - 1 else round(seconds, 1)
        end = max(end, start)
        source = SHOT_SOURCES[i]
        shots.append({
            "start": start,
            "end": end,
            "what": SHOT_WHAT[i],
            "source": source,
            "credit": footage.credit("", footage_channel) if source == SRC_THIRD else None,
            "missing": False,
        })
        start = end
    return shots


# -- fake workers: step progress with sleeps, produce plausible data ------------------------------
def _steps(ctx: "StageContext", seconds: float, steps: int = 10) -> None:
    for i in range(1, steps + 1):
        ctx.sleep(seconds / steps)
        ctx.progress(100.0 * i / steps)


def fake_breakdown(job: JobInfo, ctx: "StageContext") -> None:
    _steps(ctx, 6.0)


def make_breakdown(runner: breakdown.Runner = breakdown.run) -> Callable[[JobInfo, "StageContext"], None]:
    """The real Breakdown worker. `runner(video_id, model)` does the paid call; tests pass their own."""

    def real_breakdown(job: JobInfo, ctx: "StageContext") -> None:
        d = ctx.data
        video_id = d.video_id()
        idea = d.idea()
        if idea:  # made from an idea: there is nothing to watch, so nothing is asked of a model and nothing is paid
            if not d.breakdown():
                d.set_breakdown(breakdown.of_idea(idea, d.idea_said()))
                ctx.log("This Short is made from your idea, not from a source Short, so there is nothing to break down. Its facts are researched at Script")
            ctx.progress(100)
            return
        if not video_id:  # a sample job: there is no Short to send anywhere
            ctx.log("No source Short on this job, so the breakdown is pretend")
            return fake_breakdown(job, ctx)
        if d.breakdown():  # already done before a restart or a retry further down the line
            ctx.progress(100)
            return
        model = d.model("breakdown")
        why = ""
        for attempt in (1, 2):  # a breakdown that fails its checks gets one more go
            ctx.progress(10 if attempt == 1 else 55)
            try:
                r = runner(video_id, model)
            except breakdown.BreakdownError as e:
                ctx.fail(str(e), cause=e)
            ctx.progress(50 if attempt == 1 else 95)  # also where a removed job or a shutdown is noticed
            d.add_cost(r["cost"])
            ctx.log(f"Breakdown by {model}: ${r['cost']:.4f} ({r['tokens_in']:,} tokens in, {r['tokens_out']:,} out)")
            b = r["breakdown"]
            ctx.keep(f"Checks on reply {attempt}", f"The Short's real length, from its YouTube page: {r['real_seconds']} s (None = the page did not say). "
                     + (f"The reply was read as: duration_seconds {b['duration_seconds']}; {len(b['transcript'])} transcript lines, the last ending at {max(x['end'] for x in b['transcript'])} s; "
                        f"{len(b['beats'])} beats, the last ending at {max((x['end'] for x in b['beats']), default=None)} s. " if b else "The reply could not be read at all. ")
                     + f"Notes on how its times were read: {r.get('notes') or 'none'}. Checks failed: {r['problems'] or 'none'}.")
            for note in r.get("notes") or []:  # its times were minutes and seconds, and were read as such
                ctx.log(note)
            if b is not None and not r["problems"]:
                b["real_seconds"] = r["real_seconds"]
                b["model"] = model
                d.set_breakdown(b)
                d.set_source_seconds(r["real_seconds"])
                ctx.log(f"{len(b['transcript'])} transcript lines, {len(b['beats'])} beats, {len(b['on_screen'])} on-screen notes")
                ctx.progress(100)
                return
            why = r["problems"][0]
            ctx.log(f"Breakdown rejected: {why}")
        ctx.fail(f"The breakdown failed its checks twice. {why}")

    return real_breakdown


def fake_script(job: JobInfo, ctx: "StageContext") -> None:
    _steps(ctx, 5.0, 8)
    d = ctx.data
    if not d.script().strip():  # a script the user already typed is never overwritten
        v = d.variant() % len(REWRITES)
        d.set_script(REWRITES[v])
        ctx.log(f"Pretend rewrite written (version {v + 1})")


Researcher = Callable[[str, str, str, str], dict[str, Any]]
ClipFinder = Callable[..., dict[str, Any]]
Auditor = Callable[[dict[str, Any], dict[str, Any], str], dict[str, Any]]
IdeaResearcher = Callable[[str, str, str], dict[str, Any]]
NO_FACTS_FOR_IDEA = ("No sourced facts could be found for this idea, and nothing is made up to fill a Short. "
                     "Press Retry to search again, or remove it and add the idea again with the game, company or event named.")


def make_script(runner: rewrite.Runner = rewrite.run, researcher: Optional[Researcher] = None,
                clip_finder: Optional[ClipFinder] = None, auditor: Optional[Auditor] = None,
                idea_researcher: Optional[IdeaResearcher] = None) -> Callable[[JobInfo, "StageContext"], None]:
    """The real Script worker. `runner(breakdown, model, previous, feedback)` does the paid call,
    `researcher(title, published, said, model)` the web research for a source that is too short (research.run) and
    `clip_finder(clips, story, cache, models, log=..., burned_captions=...)` settles where each played clip comes
    from (clips.resolve). `auditor(breakdown, draft, model)` is the AI audit of a draft that passed its checks
    (audit.run): one more paid call that rewords what sounds machine-written, and a hard ban it leaves behind fails
    the draft like any other check. The stage table passes the real four. A worker made without a researcher adds
    no research, one made without a clip finder treats every line as the narrator's, and one made without an auditor
    sends the draft on as written: so a test that passes only its own runner can never reach the network.
    `idea_researcher(idea, today, model)` finds the facts of a job made from an idea (research.idea): such a job has
    no other material, so with no researcher, or no fact found, it stops and says so."""

    def settle_clips(job: JobInfo, ctx: "StageContext", b: dict[str, Any]) -> list[dict[str, Any]]:
        """Where each played clip of the source comes from, settled once per job and kept (`jobs.clips`)."""
        d = ctx.data
        have = d.clips()
        if have is not None or not b.get("clips") or clip_finder is None:
            return have or []
        story = {"video_id": d.video_id(), "title": job.title, "channel": d.channel(), "published": d.published()}
        got = clip_finder(b["clips"], story, d.paths()["cache"], {"pick": d.model("footage"), "watch": d.model("breakdown")},
                                              log=ctx.log, burned_captions=bool(b.get("captions")))
        d.add_cost(got.get("cost") or 0.0)
        d.set_clips(got["clips"])
        for r in got["clips"]:
            if r["from"] == "narrated":
                ctx.log(f"Clip {r['n']} ({r['who'] or 'speaker not named'}) could not be fetched at all, so its words are narrated with who said them. Find the clip and edit it in by hand.")
        return got["clips"]

    def find_research(job: JobInfo, ctx: "StageContext", said: str, idea: bool = False) -> list[dict[str, Any]]:
        """The researched facts for a source that is too short, found once per job and kept (`jobs.research`).
        A search that cannot be made is tried again with the stage; on the last try the script is written without.
        For a job made from an idea (`idea`) the facts are all it has: a search that fails, or finds nothing, stops
        the job, and nothing is kept, so the next try searches again."""
        d = ctx.data
        have = d.research()
        if have is not None or (idea_researcher if idea else researcher) is None:
            return list((have or {}).get("found") or [])
        model = d.model("research")
        try:
            r = idea_researcher(said, time.strftime("%Y-%m-%d"), model) if idea else researcher(job.title, d.published(), said, model)
        except ModelError as e:
            d.add_cost(float(getattr(e, "cost", 0.0) or 0.0))
            if idea:
                ctx.fail(f"The research for this idea did not work. {e}", cause=e)
            if not e.retry or not ctx.last_try:
                ctx.fail(f"The research for added context did not work. {e}", cause=e)
            ctx.log(f"The research for added context did not work ({e}), so the script is written without it")
            return []
        d.add_cost(r["cost"])
        if idea and not r["facts"]:
            ctx.log(f"Research by {model}: no usable fact in {r.get('pages', 0)} pages, ${r['cost']:.4f}")
            return []
        d.set_research({"found": r["facts"], "facts": [], "cost": r["cost"], "pages": r.get("pages"), "added_seconds": 0.0, "note": ""})
        ctx.log(f"Research by {model}: {len(r['facts'])} usable facts from {r.get('pages', 0)} pages, ${r['cost']:.4f}"
                + (f" ({len(r['dropped'])} dropped: not backed by the page they named, or from a page dated after the Short)" if r.get("dropped") else ""))
        return r["facts"]

    def real_script(job: JobInfo, ctx: "StageContext") -> None:
        d = ctx.data
        b = d.breakdown()
        if not b:  # a sample job: nothing real to rewrite
            return fake_script(job, ctx)
        if not d.needs_writing():  # a draft is already there (yours, or the model's from before a restart or a retry)
            ctx.progress(100)
            return
        # The length this Short has to reach decides what the rewrite does (rewrite.plan). A played clip is settled
        # first: one that cannot be played at all is narrated, so the writer is given it as the narrator's line.
        records = settle_clips(job, ctx, b)
        lost = {r["n"] for r in records if r["from"] == "narrated"} if records else {c["n"] for c in b.get("clips") or []}
        if lost:
            b = dict(b, clips=[c for c in b["clips"] if c["n"] not in lost],
                     transcript=[{k: v for k, v in row.items() if k not in ("clip", "speaker", "who")} if row.get("clip") in lost else row for row in b["transcript"]])
        shape = rewrite.plan(b)
        asked = d.brief()["notes"]
        if asked:  # what the user wrote in the Start again window goes to the writer too
            b = dict(b, editor_notes=asked)
            ctx.log("Your notes are given to the script writer")
        facts: list[dict[str, Any]] = []
        if shape["mode"] == "expand":
            if researcher is not None and d.research() is None:
                ctx.log(f"The source would run about {shape['estimate']:.0f} s in this voice, under the {rewrite.HOUSE_FLOOR_SECONDS:.0f} s floor, so real context is researched to add to it")
            facts = find_research(job, ctx, " ".join(shape["beats"]))
            b = dict(b, research=facts)
        elif shape["mode"] == "present" and shape.get("kind") == "idea":
            if idea_researcher is not None and d.research() is None:
                ctx.log("This Short is made from your idea, so its facts are researched first")
            facts = find_research(job, ctx, shape["news"], idea=True)
            if not facts and not shape["beats"]:  # an idea taken from a video still has what that video states
                ctx.fail(NO_FACTS_FOR_IDEA, retry=False)
            if not facts:
                ctx.log("No sourced fact was found by research, so the script rests on what the video this idea came from states")
            b = dict(b, research=facts)
        elif shape["mode"] == "present":
            if researcher is not None and d.research() is None:
                ctx.log("The source is a skit, so the real thing it makes fun of is researched and presented instead" if shape.get("kind") == "skit"
                        else "The source is a reaction, not a report, so the news underneath it is researched and presented instead")
            said = " ".join([shape["news"]] + shape["screen"] + shape["beats"])
            facts = find_research(job, ctx, said)
            if not shape["news"] and not shape["screen"] and not facts:
                ctx.fail("This Short is a skit, and no real point could be found underneath it to present. Skip it, or write the script by hand." if shape.get("kind") == "skit"
                         else "This Short is one person's opinion, and no news could be found underneath it to present. Skip it, or write the script by hand.", retry=False)
            b = dict(b, research=facts)
        elif shape["mode"] == "tighten":
            ctx.log(f"The source would run about {shape['estimate']:.0f} s in this voice, over the {rewrite.HOUSE_CEILING_SECONDS:.0f} s target, so it is tightened to about {rewrite.TARGET_SECONDS:.0f} s")
        model = d.model("script")
        previous = d.script()  # also how a draft knows the user has typed meanwhile: see set_written_script
        feedback = None
        r: dict[str, Any] = {}

        def kept() -> None:
            ctx.log("Kept your text; the new draft was discarded")
            ctx.progress(100)

        def finish(r: dict[str, Any]) -> None:
            """A draft is in the editor: note what it is, which facts and clips it uses, and how long it should run."""
            seconds = float(r.get("seconds") or 0.0) or rewrite.script_seconds(r["script"], {x["n"]: float(x["seconds"]) for x in records})
            d.set_script_plan({"mode": r.get("mode") or shape["mode"], "seconds": seconds, "match": r["match"], "blocks": r.get("blocks") or []})
            ctx.log(f"Draft written, {len(' '.join(voice.split_for_voice(r['script'])).split())} words of narration, {r['match']}% match to the source, about {seconds:.0f} s when voiced")
            played = {p["n"] for p in voice.script_blocks(r["script"]) if p["kind"] == "clip"}
            if records:
                d.set_clips([dict(x, used=x["n"] in played or x["from"] == "narrated") for x in records])
            note = ""
            if shape["mode"] in ("expand", "present"):
                used = [facts[n - 1] for n in r.get("used") or [] if 1 <= n <= len(facts)]
                if seconds < rewrite.HOUSE_FLOOR_SECONDS:
                    why = "no usable research was found to add to it" if not facts else "every usable researched fact is in and nothing was padded"
                    note = f"About {seconds:.0f} s, under the {rewrite.HOUSE_FLOOR_SECONDS:.0f} s floor: {why}."
                    ctx.log(f"Note: this Short will run about {seconds:.0f} s, under the {rewrite.HOUSE_FLOOR_SECONDS:.0f} s floor, because {why}. Nothing was invented to reach it.")
                rec = d.research() or {"found": facts, "cost": 0.0, "pages": 0}
                d.set_research(dict(rec, facts=used, added_seconds=round(max(0.0, seconds - shape["estimate"]), 1) if shape["mode"] == "expand" else 0.0, note=note))
                if used and shape["mode"] == "present":
                    ctx.log(f"Used from research: {len(used)} facts. Each is listed with its source in the Script section")
                elif used:
                    ctx.log(f"Added from research: {len(used)} facts, about {max(0.0, seconds - shape['estimate']):.0f} s. Each is listed with its source in the Script section")

        def audited(r: dict[str, Any], model: str) -> dict[str, Any]:
            """The draft after the AI audit (audit.run), with what the audit did said in the job history."""
            r = auditor(b, r, model)
            a = r.get("audit") or {}
            d.add_cost(float(a.get("cost") or 0.0))
            if a.get("ran"):
                ctx.log(f"AI audit by {model}: ${a['cost']:.4f} ({a['tokens_in']:,} tokens in, {a['tokens_out']:,} out)")
            if a.get("used"):
                ctx.log(f"AI audit: {a['changed']} of {a['blocks']} blocks reworded to sound less machine-written. Lint before: {a['before']}. After: {a['after']}. {a.get('why') or ''}".strip())
            else:
                ctx.log(f"AI audit: the draft stands as written, because {a.get('why') or 'nothing was changed'}. Lint: {a.get('before') or 'not run'}")
            for m in a.get("measures") or []:
                ctx.log(f"AI audit note (not a failed check): {m}")
            for k in a.get("kept") or []:
                ctx.log(f"AI audit kept on purpose: {k}")
            for f in a.get("flags") or []:
                ctx.log(f"The auditor flags for you: {f}")
            ctx.keep("AI audit", json.dumps(a, ensure_ascii=False))
            return r

        for attempt in (1, 2):  # a draft that fails its checks gets one more go, told what was wrong
            ctx.progress(10 if attempt == 1 else 55)
            try:
                r = runner(b, model, previous, feedback)
            except ModelError as e:
                ctx.fail(str(e), cause=e)
            ctx.progress(50 if attempt == 1 else 95)
            d.add_cost(r["cost"])
            ctx.log(f"Script by {model}: ${r['cost']:.4f} ({r['tokens_in']:,} tokens in, {r['tokens_out']:,} out)")
            ctx.keep(f"Checks on draft {attempt}", f"{len(r['script'].split())} words, {r['match']}% match to the source, written to {r.get('mode') or shape['mode']} "
                     f"(estimated {r.get('seconds') or '?'} s; the source alone {shape['estimate']} s). Checks failed: {r['problems'] or 'none'}.")
            if auditor is not None and r["script"] and not r["problems"]:
                r = audited(r, model)
            if r["script"] and not r["problems"]:
                if not d.set_written_script(r["script"], previous):
                    return kept()
                finish(r)
                ctx.progress(100)
                return
            feedback = r["problems"]
            ctx.log(f"Draft rejected: {feedback[0]}")
        # Both drafts failed. While the engine will still try again by itself, the draft is dropped: left in the
        # editor it would count as written, and the next try would send it on, unchecked, instead of writing a new
        # one. On the last try it is kept, for the user to fix by hand: Retry then sends on what is in the editor.
        # Text the user typed meanwhile stands on any try, as it would against a draft that passed.
        if r.get("script") and (ctx.last_try or d.script() != previous):
            if not d.set_written_script(r["script"], previous):
                return kept()
            if records:
                played = {p["n"] for p in voice.script_blocks(r["script"]) if p["kind"] == "clip"}
                d.set_clips([dict(x, used=x["n"] in played or x["from"] == "narrated") for x in records])
            ctx.fail(f"The draft failed its checks twice. {feedback[0]} It is in the editor: fix it and press Retry, or press Rewrite.")
        ctx.fail(f"The draft failed its checks twice. {feedback[0]}")

    def for_the_voice(job: JobInfo, ctx: "StageContext") -> None:
        """Every length estimate of this run is for the voice that will read the script (each has its own pace)."""
        with rewrite.voiced_by(ctx.data.voice_id()):
            real_script(job, ctx)

    return for_the_voice


def fake_voice(job: JobInfo, ctx: "StageContext") -> None:
    d = ctx.data
    texts = split_chunks(d.script())
    if not texts:
        ctx.fail("The script is empty, so there is nothing to voice.", retry=False)
    if not d.chunks():
        d.put_chunks(texts)
    chunks = d.chunks()
    n = len(chunks)
    done = sum(1 for c in chunks if c["status"] == "ready")
    per = 10.0 / n
    for c in chunks:
        if c["status"] == "ready":
            continue
        i = c["index"]
        d.update_chunk(i, status="generating", progress=0)
        for k in range(1, 5):
            ctx.sleep(per / 4)
            d.update_chunk(i, progress=25 * k)
            ctx.progress(100.0 * (done + k / 4) / n)
        d.update_chunk(i, status="ready", progress=100, take=c["take"] + 1)
        done += 1
    ctx.log(f"Voiced {n} chunks")


def real_voice(job: JobInfo, ctx: "StageContext") -> None:
    """The real Voice worker: one take per chunk in the chosen voice (paid Seed Speech, or the free local clone).
    Chunks already voiced are left alone."""
    d = ctx.data
    if not d.breakdown():  # a sample job: nothing real to voice
        return fake_voice(job, ctx)
    parts = voice.script_parts(d.script())
    if not any(p["kind"] == "voice" for p in parts):
        ctx.fail("The script is empty, so there is nothing to voice.", retry=False)
    if not d.chunks():  # one chunk per part, in order: a played clip is a chunk too, with its own sound and no take
        d.put_chunks([p["text"] for p in parts], [p["n"] if p["kind"] == "clip" else None for p in parts])
    chunks = d.chunks()
    n = len(chunks)
    done = sum(1 for c in chunks if c["status"] == "ready")
    spent = 0.0
    ctx.progress(100.0 * done / n)
    for c in chunks:
        if c["status"] == "ready":
            continue
        i = c["index"]
        if c.get("clip"):  # never sent to the voice: the clip's own sound is cut from its file
            try:
                d.clip_chunk(i)
            except clips.ClipError as e:
                ctx.fail(f"Chunk {i + 1} (a played clip): {e}", cause=e)
            done += 1
            ctx.progress(100.0 * done / n)
            continue
        try:
            r = d.voice_chunk(i)  # buys the take, or hands back the one a regeneration just finished: never two at once
        except voice.VoiceError as e:
            d.update_chunk(i, status="pending", progress=0)
            ctx.keep(f"The chunk that failed: {i + 1} of {n} ({done} already voiced and kept)", c["text"])
            ctx.fail(f"Chunk {i + 1}: {e}", cause=e)
        spent += r["credits"]
        done += 1
        if r["note"]:
            ctx.log(f"Chunk {i + 1}: {r['note']}")
        ctx.progress(100.0 * done / n)
    played = sum(1 for c in chunks if c.get("clip"))
    ctx.log(f"Voiced {n - played} chunks, {spent:g} credits this run" + (f"; {played} played clip{'s' if played > 1 else ''} keep{'' if played > 1 else 's'} {'their' if played > 1 else 'its'} own sound" if played else ""))


def fake_master(job: JobInfo, ctx: "StageContext") -> None:
    _steps(ctx, 4.0, 6)
    ctx.data.set_master(make_master(job.id, len(ctx.data.script().split())))


def real_master(job: JobInfo, ctx: "StageContext") -> None:
    """The real Master worker: join the takes, level to the house target, measure the result. Runs on this PC."""
    d = ctx.data
    if not d.breakdown():  # a sample job has no audio to join
        return fake_master(job, ctx)
    ctx.progress(10)
    try:
        m = d.build_master()
    except master.MasterError as e:
        ctx.fail(str(e), cause=e)
    ctx.log(f"Voice track built: {m['lufs']} LUFS, peak {m['peak']} dB, {m['seconds']} s from {len(m['takes'])} takes")
    # The length is only known now. Outside the house range it is said, never cured by buying voice again.
    if not rewrite.TRACK_LOW <= m["seconds"] <= rewrite.TRACK_HIGH:
        side = "under" if m["seconds"] < rewrite.TRACK_LOW else "over"
        ctx.log(f"Note: the voice track is {m['seconds']:.0f} s, {side} the {rewrite.HOUSE_FLOOR_SECONDS:.0f} to {rewrite.HOUSE_CEILING_SECONDS:.0f} s this Short was written for. "
                "No voice was bought again. To change the length, edit the script and voice it again.")
    ctx.progress(100)


def fake_shots(job: JobInfo, ctx: "StageContext") -> None:
    _steps(ctx, 5.0, 8)
    master = ctx.data.master()
    if not master:
        ctx.fail("The voice track has not been mastered yet, so shots cannot be timed.", retry=False)
    ctx.data.set_shots(make_shots(job.id, master["seconds"], ctx.data.footage_channel_name() or job.channel))


def fake_footage(job: JobInfo, ctx: "StageContext") -> None:
    d = ctx.data
    shots = d.shots()
    if not shots:
        ctx.fail("There is no shot plan to find footage for.", retry=False)
    fail_at = min(3, len(shots) - 1) if d.take_fail_once() else None  # demo only: fail once, then succeed
    n = len(shots)
    for i in range(n):
        ctx.sleep(9.0 / n)
        if i == fail_at:
            shots[i]["missing"] = True
            d.set_shots(shots)
            ctx.fail(f'Shot {i + 1}: no clip found for "{shots[i]["what"].lower()}"')
        shots[i]["missing"] = False
        d.set_shots(shots)
        ctx.progress(100.0 * (i + 1) / n)


def fake_assemble(job: JobInfo, ctx: "StageContext") -> None:
    _steps(ctx, 12.0, 12)


def shots_worker(planner: Optional[shots.Planner] = None, gamer: Optional[Callable[..., list[str]]] = None) -> Callable[[JobInfo, "StageContext"], None]:
    """The real Shot plan worker. `planner(title, cells, model)` does the paid call; tests pass their own.

    Before the plan, `gamer` (games.find) is asked which game the Short is mainly about and what every other game is
    named for. It is asked about OUR script, the words that are voiced, not the source's: the rewrite adds researched
    context, and a comparison it brought in is as much a comparison as one the source made. Asked with the real
    planner only, or when a test passes its own; kept on the breakdown as `games`."""
    if gamer is None and planner is None:
        gamer = games.find

    def real_shots(job: JobInfo, ctx: "StageContext") -> None:
        d = ctx.data
        if not d.breakdown():  # a sample job
            return fake_shots(job, ctx)
        m = d.master() or {}
        if not m.get("chunks"):
            ctx.fail("The voice track has not been built yet, so shots cannot be timed.", retry=False)
        texts = [c["text"] for c in d.chunks()]
        model = d.model("shots")
        b = d.breakdown() or {}
        if gamer is not None:  # asked again at every plan, the script may have changed; never fails the stage: without an answer the planner decides by itself
            spent = {"cost": 0.0, "tokens_in": 0, "tokens_out": 0}
            asked = dict(b, transcript=[{"text": t} for t in texts])
            for note in gamer(asked, d.title(), games.DEFAULT_MODEL, spent):
                ctx.log(note)
            d.add_cost(spent["cost"])
            if asked.get("games"):
                b = dict(b, games=asked["games"])
                d.set_breakdown(b)
        why, cause = "", None
        for attempt in (1, 2):
            ctx.progress(20 if attempt == 1 else 60)
            try:
                known = things.of(d.own()["dir"], (b.get("games") or {}).get("main") or "") if planner is None else []
                plan = shots.build(d.title(), m["chunks"], texts, m["seconds"], model, planner, b.get("games"), known, d.brief()["notes"])
            except ModelError as e:
                why, cause = str(e), e
                ctx.log(f"Shot plan rejected: {why}")
                if not e.retry:  # only the user can cure it (no key, no credit): asking again changes nothing
                    break
                continue
            d.add_cost(plan["cost"])
            d.set_shots(plan["shots"])
            names = plan.get("subjects") or [plan["game"]]
            about = f"\"{plan['game']}\"" if len(names) < 2 else f"{len(names)} subjects ({', '.join(names[:8])}{', ...' if len(names) > 8 else ''}), mainly \"{plan['game']}\""
            ctx.log(f"Shot plan by {model}: {len(plan['shots'])} shots for {about}, ${plan['cost']:.4f}")
            for blk in plan.get("blocks") or []:
                ctx.log(f"Block: shots {blk['shots'][0] + 1} to {blk['shots'][-1] + 1} explain \"{blk['topic']}\" ({blk['group'] or 'no group given'})"
                        + (", a thing on file for this game" if blk["looks"] else "") + ". Footage for them must show it, or failing that the same kind of thing.")
            ctx.progress(100)
            return
        ctx.fail(f"The shot plan could not be made. {why}", cause=cause)

    return real_shots


def footage_worker(finder: Optional[footage.Finder] = None, matcher: Optional[match.Matcher] = None,
                   looker: Optional[framing.Look] = None, snapper: Optional[framing.Snap] = None,
                   topic_finder: Optional[Callable[..., dict[str, Any]]] = None) -> Callable[[JobInfo, "StageContext"], None]:
    """The real Footage worker. Both run once per subject of the Short (one game = once): `finder(subject,
    seconds_on_screen, log)` returns that subject's sources and `matcher(subject, its_shots, its_sources, log)` says
    which scene suits each of its shots (see match.run); tests pass their own of both.
    `looker(what_the_footage_is_of, frames)` and `snapper(file, time, crop)` are the framing's eyes (framing.apply):
    the model that says where the subject is in a frame, and the frame grabber. Left out, the real ones are used,
    except when a finder or matcher of the test's own is passed: then nothing is looked at, so no test reaches the
    network by accident."""

    def real_footage(job: JobInfo, ctx: "StageContext") -> None:
        d = ctx.data
        if not d.breakdown():  # a sample job
            return fake_footage(job, ctx)
        whole = d.shots()
        if not whole:
            ctx.fail("There is no shot plan to find footage for.", retry=False)
        # A shot that plays a clip with its own sound (`clip`, set by the Script side) already has its picture: it
        # is left out of the search and the placing, and put back where it was. It is still framed, below.
        keep = [i for i, s in enumerate(whole) if not s.get("clip")]
        plan = [whole[i] for i in keep]
        if plan and all(s.get("file") and not s.get("missing") and Path(s["file"]).is_file() for s in plan):
            ctx.progress(100)  # every shot already has its clip (a retry further down the line)
            return
        if not plan:  # the whole Short is played clips: nothing to search for, only to frame
            model, p = d.model("match"), d.paths()
            filled = frame_shots(ctx, whole, [], model, p["cache"], looker, snapper, real=not (finder or matcher))
            d.set_footage(filled, places.with_clip_rows({"sources": [], "wants": [[] for _ in filled]}, filled))
            ctx.progress(100)
            return
        p = d.paths()
        subjects = footage.subjects_of(plan, job.title)
        main = shots.main_subject(plan) or subjects[0]["name"]
        many = len(subjects) > 1
        pick_model, model = d.model("footage"), d.model("match")
        find_one: footage.FindOne = (lambda sub, allowed, log: finder(sub["name"], sub["seconds"], log)) if finder else (
            lambda sub, allowed, log: footage.find_sources(sub["name"], sub["seconds"], log, library=p["library"], cache=p["cache"], model=pick_model,
                                                           kind=sub["kind"], phrase=sub["search"], limit=allowed))
        ctx.progress(10)
        found = footage.find_for_subjects(subjects, ctx.log, find_one, lambda done: ctx.progress(10 + 40 * done / len(subjects)),
                                          procs.together, footage.SUBJECTS_AT_ONCE)
        d.add_cost(found["cost"])
        # -- LINKS: videos the user named when starting this Short again (links.py) are footage of its main subject,
        # ahead of what was found, each marked with what it is for. Not with a test's finder or matcher.
        brief = d.brief() if not (finder or matcher) else links.blank()
        if brief["links"]:
            try:
                added = links.sources(brief["links"], p["cache"], ctx.log)
            except (JobCancelled, EngineStopping, StageFailed):
                raise
            except Exception as e:  # an extra: the Short is made from what was found
                ctx.log(f"Your links could not be used ({type(e).__name__}).")
                added = []
            if added:
                found["sources"][main] = added + list(found["sources"].get(main) or [])
                found["errors"].pop(main, None)
        # -- BLOCKS: a passage that explains one thing (shots.set_blocks) gets a search of its own for footage that
        # shows that thing, added to its game's sources. `topic_finder(game, block, log, have)` is the test's own;
        # with a test's finder or matcher and none given, nothing is searched. Finding nothing is no failure.
        blocks = [b for b in shots.blocks(plan) if any(s["name"] == b["subject"] and s["kind"] == "game" for s in subjects)]
        blocked = {i for b in blocks for i in b["shots"]}
        seek = topic_finder or (None if (finder or matcher) else (
            lambda game, b, log, have: footage.find_topic_sources(game, b["topic"], b["group"], b["looks"], log, cache=p["cache"], model=pick_model, have=have)))
        for b in sorted(blocks, key=lambda b: -len(b["shots"]))[:footage.MAX_BLOCKS] if seek else []:
            name = b["subject"]
            try:
                # Footage the game file says shows the thing comes first, and when there is some nothing is searched for.
                thing = things.find(things.of(d.own()["dir"], name), b["topic"]) if topic_finder is None else None
                pinned = things.sources(thing, p["cache"], ctx.log) if thing else []
                if pinned:
                    ctx.log(f"\"{b['topic']}\": {len(pinned)} stretch{'es' if len(pinned) > 1 else ''} of footage from the game file")
                got = {"sources": pinned, "cost": 0.0} if pinned else seek(name, b, ctx.log, {s["file"] for s in found["sources"].get(name) or []})
            except (JobCancelled, EngineStopping, StageFailed):
                raise
            except Exception as e:  # an extra: the block is then matched against the game's other footage
                ctx.log(f"No search could be made for footage of \"{b['topic']}\" ({type(e).__name__}); its shots use the game's other footage.")
                continue
            d.add_cost(got.get("cost") or 0.0)
            if got.get("sources"):
                found["sources"][name] = list(found["sources"].get(name) or []) + got["sources"]
                found["errors"].pop(name, None)
            else:
                ctx.log(f"Nothing official was found that shows \"{b['topic']}\"; its shots are matched to the nearest {b['group'] or 'fitting'} footage of {name} instead.")
        # -- OWN FOOTAGE: some of a game's shots show the user's own recordings, where they are indexed (own.py).
        # Those shots are filled as a subject of their own (`name + own.TAG`) from clips cut out for them; the rest
        # of the game's shots are matched and filled from the trailers as before.
        mine_of: dict[str, list[int]] = {}        # game -> its shots that show own footage
        clips_of: dict[str, list[dict[str, Any]]] = {}
        index_of: dict[str, dict[str, Any]] = {}
        cfg = d.own()
        hook = 0 if float(plan[0].get("start") or 0.0) < 0.05 else None
        for sub in subjects if cfg["percent"] != 0 else []:
            name = sub["name"]
            if sub["kind"] != "game" or (cfg["games"] is not None and not any(g == name or shots.same_subject(g, name) for g in cfg["games"])):
                continue
            idx = own.find(cfg["dir"], name)
            if not idx:
                continue
            others = bool(found["sources"].get(name))
            # A block shows the thing it explains, which the recordings are not indexed for: its shots stay off own
            # footage while the game has any other.
            free = [i for i in sub["shots"] if i not in blocked] if others else sub["shots"]
            picks = own.pick_shots(free, cfg["percent"] if others else 100, hook if others else None)
            if not picks:
                continue
            try:
                got = own.take(idx, min(len(picks), own.MAX_CLIPS), ctx.log, cache=p["cache"],
                               asked=[f"{plan[i].get('words') or ''} {plan[i].get('what') or ''}" for i in picks if 0 <= i < len(plan)])
            except (JobCancelled, EngineStopping, StageFailed):
                raise
            except Exception as e:  # own footage is an extra: whatever goes wrong, the Short is made from the rest
                ctx.log(f"Your own footage of \"{name}\" was left out: it could not be read ({type(e).__name__}).")
                continue
            if not got:
                continue
            mine_of[name], clips_of[name], index_of[name] = picks, got, idx
            found["errors"].pop(name, None)
            ctx.log(f"Your own footage: {len(got)} clips of {idx['game']} for {len(picks)} of its {len(sub['shots'])} shots"
                    + ("" if others else " (nothing else was found for it)"))
        # -- FILLER: a Short about a company or a person may find nothing official at all (job 62, 2026-12-08: Twitch's
        # new CEO). Rather than stop, it then shows the user's own gameplay (Richard, 2026-12-08): one indexed game,
        # a different one from job to job, given to the main subject and lent to the rest. Not while a search may
        # yet work on another try, and not when own footage is switched off (0%).
        if not found["sources"] and not clips_of and cfg["percent"] != 0 and not any((found.get("retry") or {}).values()):
            pool = [x for x in own._all(cfg["dir"]) if x["stretches"]
                    and (cfg["games"] is None or any(g == x["game"] or shots.same_subject(g, x["game"]) for g in cfg["games"]))]
            sub = next((x for x in subjects if x["name"] == main), subjects[0])
            if pool:
                idx = pool[job.id % len(pool)]
                try:
                    got = own.take(idx, min(len(plan), own.MAX_CLIPS * 2), ctx.log, cache=p["cache"])
                except (JobCancelled, EngineStopping, StageFailed):
                    raise
                except Exception as e:
                    ctx.log(f"Your own footage of \"{idx['game']}\" could not be read ({type(e).__name__}).")
                    got = []
                if got:
                    main = sub["name"]
                    mine_of[main], clips_of[main], index_of[main] = list(sub["shots"]), got, idx
                    found["errors"].clear()
                    ctx.log(f"No official footage was found for this Short, so it shows your own footage of {idx['game']} instead ({len(got)} clips).")
        # -- end of OWN FOOTAGE (the filling below knows the two halves as `parts`)
        if not found["sources"] and not clips_of:  # nothing for any subject: the one reason this stage stops a job
            # Worth another go when any subject failed for a passing reason (a download, the network, a bad answer).
            # When every search simply found nothing to use, only the user can cure it, with clips of their own.
            ctx.fail(found["errors"].get(main) or next(iter(found["errors"].values()), "No footage was found for this Short."),
                     retry=any((found.get("retry") or {}).values()))
        sources_of = found["sources"]
        wants_of: dict[str, Any] = {}

        def pair(sub: dict[str, Any]) -> Optional[dict[str, Any]]:
            name = sub["name"]
            who = f"Footage for \"{name}\"" if many else "Footage"
            log = (lambda text: ctx.log(f"{name}: {text}")) if many else ctx.log
            try:  # matching is a nicety: whatever goes wrong in it, the shots are still placed, in trailer order
                if matcher:
                    return matcher(name, [plan[i] for i in sub["shots"]], sources_of[name], log)
                return match.run(name, [plan[i] for i in sub["shots"]], sources_of[name], log, model=model, cache=p["cache"], kind=sub["kind"], notes=brief["notes"])
            except (JobCancelled, EngineStopping, StageFailed):
                raise
            except Exception as e:
                ctx.log(f"{who} was placed in trailer order: matching did not work ({type(e).__name__}).")
                return None

        # Each subject as it is filled: its shots on other footage, then (under `name + own.TAG`) its shots on own footage.
        parts: list[dict[str, Any]] = []
        fill_from = dict(sources_of)
        for sub in subjects:
            own_shots = set(mine_of.get(sub["name"]) or ())
            rest = [i for i in sub["shots"] if i not in own_shots]
            if rest:
                parts.append(dict(sub, shots=rest))
            if own_shots:
                parts.append(dict(sub, name=sub["name"] + own.TAG, shots=sorted(own_shots)))
                fill_from[sub["name"] + own.TAG] = clips_of[sub["name"]]
        served = [sub for sub in parts if sub["name"] in sources_of]
        for sub, got in zip(served, procs.together([lambda sub=sub: pair(sub) for sub in served], footage.SUBJECTS_AT_ONCE)):
            if got is not None:
                d.add_cost(got.get("cost") or 0.0)
                wants_of[sub["name"]] = got.get("wants")
        ctx.progress(85)
        try:
            filled = footage.fill_by_subject(plan, parts, fill_from, wants_of, main)
        except (KeyError, TypeError, ValueError, AttributeError):  # a matcher's answer in the wrong shape
            ctx.log("Footage was placed in trailer order: the matches could not be used.")
            filled = footage.fill_by_subject(plan, parts, fill_from, None, main)
        if clips_of:
            about = {i: sub["name"] for sub in subjects for i in sub["shots"]}
            for i, s in enumerate(filled):  # a shot lent own footage is lent it by the game, not by the half
                lender = s.get("fallback")
                if lender and lender.endswith(own.TAG):
                    s["fallback"] = None if lender[:-len(own.TAG)] == about.get(i) else lender[:-len(own.TAG)]
            for name, idx in index_of.items():  # so the next Short reaches for other stretches first
                try:
                    own.mark(idx, [s["file"] for s in filled if s.get("file") and Path(s["file"]).parent == idx["dir"] / "clips"], job.id)
                except OSError:
                    pass
            # The table knows whole subjects: a game's clips come after its other sources, and what the matcher
            # asked for is lined up with all of the game's shots (nothing for the ones on own footage).
            for sub in subjects:
                name, asked = sub["name"], wants_of.get(sub["name"])
                if name in clips_of:
                    if asked:
                        by_shot = dict(zip([i for i in sub["shots"] if i not in set(mine_of[name])], asked))
                        wants_of[name] = [by_shot.get(i) or [] for i in sub["shots"]]
                    sources_of[name] = list(sources_of.get(name) or []) + clips_of[name]
        again = footage.repeats(filled)
        if again:
            ctx.log(f"Note: {again} of {len(filled)} shots show footage already seen less than {footage.REPEAT_AFTER:.0f} s earlier. The footage found is cut too fast "
                    "to fill the Short without repeating; repeats are spaced as far apart as it allows. More clips in the footage library would cure it.")
        if len(keep) != len(whole):  # back among the clip shots, under the numbers the whole plan knows them by
            for sub in subjects:
                sub["shots"] = [keep[i] for i in sub["shots"]]
            whole = list(whole)
            for i, s in zip(keep, filled):
                whole[i] = s
            filled = whole
        filled = frame_shots(ctx, filled, subjects, model, p["cache"], looker, snapper, real=not (finder or matcher))
        # The sources are kept with the shots (where their cuts and cards are, what the matcher asked for), so a shot
        # can be moved by hand once the Short is rendered.
        # A played clip's file joins the table as a row of its own, so its shot can be slid and looked at like any other.
        d.set_footage(filled, places.with_clip_rows(places.table(subjects, sources_of, wants_of, len(filled)), filled))
        missing = [i + 1 for i, s in enumerate(filled) if s.get("missing") and not s.get("clip")]
        if missing:
            game = filled[missing[0] - 1].get("subject") or main
            ctx.fail(f"Shot {missing[0]}: no stretch of footage long enough was found. Add more clips for \"{game}\" to the footage library, then press Retry.", retry=False)
        for sub in subjects:  # say which shots show something other than what they are about, and what instead
            lent: dict[str, list[int]] = {}
            for i in sub["shots"]:
                if filled[i].get("fallback"):
                    lent.setdefault(filled[i]["fallback"], []).append(i + 1)
            for donor, numbers in lent.items():
                ctx.log(f"No footage of \"{sub['name']}\" could be used, so shot{'s' if len(numbers) > 1 else ''} {', '.join(str(n) for n in numbers)} "
                        f"show{'' if len(numbers) > 1 else 's'} \"{donor}\" instead. To fix it, add clips to a \"{sub['name']}\" folder in the footage library.")
        for b in blocks:  # how each block came out, counted on the finished plan
            its = [filled[keep[i]] if len(keep) != len(whole) else filled[i] for i in b["shots"]]
            made = {s["file"] for s in sources_of.get(b["subject"]) or [] if s.get("topic") == b["topic"]}
            hit = sum(1 for s in its if s.get("file") in made)
            ctx.log(f"Block \"{b['topic']}\": {hit} of {len(its)} shots show footage found for it"
                    + ("" if hit == len(its) else f"; the other {len(its) - hit} were matched to the nearest {b['group'] or 'fitting'} footage, or to general footage where there was none"))
        matched = sum(1 for s in filled if s.get("scene"))
        count = sum(len(v) for v in sources_of.values())
        ctx.log(f"Footage placed on {len(filled)} shots from {count} sources" + (f" for {len(sources_of)} of {len(subjects)} subjects" if many else "")
                + (f"; {matched} matched to the words by {model}, {len(filled) - matched} in trailer order" if any(wants_of.values()) else ""))
        ctx.progress(100)

    return real_footage


def frame_shots(ctx: "StageContext", filled: list[dict[str, Any]], subjects: list[dict[str, Any]], model: str, cache: Path,
                looker: Optional[framing.Look], snapper: Optional[framing.Snap], real: bool) -> list[dict[str, Any]]:
    """The last step of Footage: slide each placed shot's picture onto its subject (framing.apply). A nicety like the
    matching: whatever goes wrong, the shots are kept as placed, in the middle of their footage."""
    kinds = {sub["name"]: sub["kind"] for sub in subjects}
    if looker is None and real:
        looker = lambda logged, frames: framing.look(logged, frames, model)
    if snapper is None and (real or looker):
        snapper = match.snap

    def scenes_of(shot: dict[str, Any]) -> Optional[list[dict[str, Any]]]:
        row = {"file": shot["file"]}
        return match.load(match.cache_file(row, cache), row)

    def about(shot: dict[str, Any]) -> str:
        if shot.get("clip"):
            return framing.CLIP_ABOUT
        name = str(shot.get("fallback") or shot.get("subject") or shot.get("game") or "")
        return match._about(name, kinds.get(name, "game"))["logged"]

    try:
        got = framing.apply(filled, scenes_of, ctx.log, looker=looker, snapper=snapper, about=about)
    except (JobCancelled, EngineStopping, StageFailed):
        raise
    except Exception as e:
        ctx.log(f"The shots were left in the middle of their footage: framing did not work ({type(e).__name__}).")
        return filled
    ctx.data.add_cost(got["cost"])
    slid = sum(1 for s in got["shots"] if s.get("focus_x") is not None)
    if got["looked"] or slid:
        ctx.log(f"Framing: {slid} of {len(filled)} shots slid onto their subject, the rest left in the middle"
                + (f"; {got['looked']} shots looked at over their length ({got['frames']} frames) by {model}, ${got['cost']:.4f}" if got["looked"] else ""))
    return got["shots"]


def real_assemble(job: JobInfo, ctx: "StageContext") -> None:
    """The real Assemble worker: render the 9:16 Short. It reaches the finished folder when it is approved at Review."""
    d = ctx.data
    if not d.breakdown():  # a sample job
        return fake_assemble(job, ctx)
    ctx.progress(5)
    found = d.popups()  # the people and articles the Short talks about, as pictures over it; None = nothing to do (popups.py)
    if found is not None:
        ctx.log(f"Pop-up pictures planned: {len(found['items'])} (${found['cost']:.4f}" + (f", {found['credits']:g} Higgsfield credits" if found["credits"] else "") + ")")
    ctx.progress(10)
    try:
        done = d.render()  # with the saved edit, if the Short has one (a job sent back here from Review keeps it)
    except assemble.MissingFootage as e:
        plan = d.shots()
        for i in e.shots:  # marked on the plan, which is how Retry knows to send the job back through Footage
            plan[i].update(file=None, at=None, missing=True, source="Not found", credit=None, crop=None, scene=None)
        d.set_shots(plan)
        ctx.fail(str(e), cause=e)  # the engine sends the job back through Footage by itself, once (Engine._failed)
    except assemble.AssembleError as e:
        ctx.fail(str(e), cause=e)
    ctx.progress(90)
    ctx.log("Rendered " + ctx.e.render_line(done["result"]))
    # -- PICTURE: the check, the second half of this stage (qc.py). It looks at the render, repairs what it can and
    # renders once more when that is worth it. It never fails the stage: its own trouble is written into its result.
    first = done
    done = d.check(done)
    if done["video"].get("stamp") != first["video"].get("stamp"):
        ctx.log("Rendered again with the fixes: " + ctx.e.render_line(done["result"]))
    # -- end of PICTURE's block
    d.set_video(done["video"], done["rendered"], done.get("qc"))
    if done.get("qc"):
        ctx.log(qc.line(done["qc"]))
    ctx.progress(100)


STAGES: list[Stage] = [
    Stage(0, "scan", "Scan", "Channels checked, over-performers found", "none"),
    Stage(1, "breakdown", "Breakdown", "Transcript, beats, what is on screen", "net", work=make_breakdown()),
    Stage(2, "script", "Script", "30% rewrite. Waits for your OK", "net", gate=True, work=make_script(rewrite.run, research.run, clips.resolve, audit.run, research.idea)),
    Stage(3, "voice", "Voice", "Chunks through your cloned voice", "net", work=real_voice),
    Stage(4, "master", "Master", "Stitch, level to -14 LUFS", "cpu", work=real_master),
    Stage(5, "shots", "Shot plan", "Shots timed to the voice", "net", work=shots_worker()),
    Stage(6, "footage", "Footage", "Find and fetch each clip", "net", work=footage_worker()),
    Stage(7, "assemble", "Assemble", "Render 9:16 with captions", "gpu", work=real_assemble),
    Stage(8, "review", "Review", "Waits for your OK, then saves the file", "none", gate=True),
]
