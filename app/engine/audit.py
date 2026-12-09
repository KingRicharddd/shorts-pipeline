"""The AI audit: the last thing that happens to a script before it reaches the editor.

A draft that has passed the Script stage's own checks (rewrite.check) can still sound machine-written: an "it's not
X, it's Y" in a spelling the old check missed, a "not just X but Y", a semicolon, a stock closer. Two things are done
about it, both from the owner's AI Auditor skill (2026-12-07):

  the lint   `lint` runs the skill's own scanner over the spoken blocks. It is the skill's file, copied here byte for
             byte (audit_lint.py and audit_patterns.json; scripts/sync-auditor.py refreshes them, and the skill is
             the one place they are edited). Free.
  the pass   `run` asks a model for one wording-only rewrite of the draft under the skill's laws, then judges what
             came back: every block whose names or figures moved is put back as it was, the mix must pass the same
             checks the draft passed (rewrite.check, so the lengths and the match still hold) and must lint no worse.
             If it does not, the draft stands as the writer wrote it. So an audit can never leave a script worse
             than it found it. One paid call, about the size of the script call.

After the pass, a hard ban that is still there is a failed check like any other: the Script stage writes the draft
again, told what was wrong. One exception, because the scanner cannot hear: the contrast and reveal patterns are
loose ("Players weren't expecting that, and the first chapter is slow. You're picking up..." matches "it's not X,
it's Y"), so a hit of those two families that the auditing model kept on purpose, with its reason, does not fail the
draft. The reason is said in the job history. Every other hard ban (a word, a semicolon, a stock closer) is exact. The linter's measures (contractions, sentence variety, lists of three) are only noted in
the job history: their limits were set on longer scripts and have not been checked against approved Shorts.

The writer's own prompt (rewrite.PROMPT) is locked and is not touched by any of this.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional

from . import audit_lint, openrouter, rewrite

FILE = Path(__file__).resolve().parent / "audit_patterns.json"
MOST_FLAGS = 5
LOOSE = {"contrast", "reveal"}   # pattern families whose hits the auditing model may keep, with a reason
_I = {"i", "i'm", "i'd", "i've", "i'll"}


def _load() -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The skill's patterns and limits. A missing or damaged file never stops the app: the audit then finds nothing
    (`READY` is False and the Script stage says so in the job history)."""
    try:
        cfg = json.loads(FILE.read_text(encoding="utf-8"))
        rows = [p for p in cfg["patterns"] if isinstance(p, dict) and p.get("id") and p.get("re")]
        for p in rows:
            re.compile(p["re"])
        return rows, dict(cfg.get("limits") or {})
    except (OSError, ValueError, KeyError, TypeError, re.error):
        return [], {}


PATTERNS, LIMITS = _load()
READY = bool(PATTERNS)

PROMPT = """You are the last editor of a short-form gaming voiceover before it is recorded. The script is already correct, already the right length and already checked. Your one job is to remove writing that sounds machine-made, so it sounds like a person talking to a friend. Most blocks need nothing: a block with no tell is returned exactly as it is, character for character.

The laws, in this order:
1. Wording only. Facts are frozen. Every number, name, date, quote, attribution and hedge ("can", "about", "reportedly", "hasn't been confirmed") comes out exactly as it went in, in the same block. Never add a fact, a number, an opinion, a joke, an example or a personal experience. Never turn a digit into a word or a word into a digit.
2. Find the job, then usually delete. A machine shape is a costume for a job: correct a belief, stress a point, add a fact, change topic, land a section. If nothing real is being corrected, stressed or landed, cut the costume and let the plain fact stand.
3. Never swap a tell for its neighbour. Replace a flourish with the fact, name or reason that is already in the block (because, so, which means). "Here's the thing" does not become "Look,". "It's not X, it's Y" does not become "Forget X. Y is what counts."
4. It is spoken. Full flowing sentences with contractions. Repair rhythm by merging, growing and reordering sentences, never by chopping one into fragments.
5. One "honestly", one real list of three real things, a sentence starting with And, So or But: those are human. Keep the ones that are there, never add new ones to sound human.

Remove on sight:
- "It's not X, it's Y" and every relative: "not just X but Y", "isn't about A, it's about B", "No X. No Y. Just Z.", "you're not X, you're Y", "less like X, more like Y", "more than just".
- Narrating your own point: "that's the whole trap", "the key takeaway is", "and that changes everything", "simple as that".
- Announcers and stock openers: "let's dive in", "unpack", "buckle up", "have you ever wondered", "what if I told you", "picture this".
- Reveal theatre: "Here's the kicker", "here's where it gets interesting", "The result?", "And honestly?", "Why does this matter?", "Let that sink in".
- Stock endings: "at the end of the day", "so there you have it", "only time will tell", "whether you're a beginner or a veteran", "something for everyone".
- Essay connectors: moreover, furthermore, additionally, consequently, thus, hence, "it's worth noting", "it's important to note".
- "Right." as a reset. Runs of clipped fragments. Em and en dashes. Semicolons. A trailing clause that only says something matters (", highlighting the importance of...").
- Words nobody says: tapestry, testament to, delve, underscore, embark, game-changer, revolutionary, groundbreaking, paradigm shift.

What must not change:
- The number of blocks and their order. One block out for every block in.
- Each block's length: stay within about 10 percent of the word count given. If a cut leaves a block short, let the sentence beside it carry the fact in more natural words. Never pad.
- The hook's opening move and its promise. A hook is allowed to be bold.
- The last block ends on one short question to the viewer about the topic. Keep it a question.
- Words in ALL CAPS are stress marks for the voice. Keep them where they are.
- A played clip (given as {"clip": ...}) is a recording, not yours. The blocks around it must still lead into it and pick up from it.
- No brackets, labels, emoji, hashtags or links. No sign-off, no request to subscribe, like or follow.

"lint" lists what a scanner found, by block. It finds candidates and cannot hear: fix what is really a tell, and read every block for what it missed. When a "lint" entry is not a tell at all (the words match a pattern, but the sentence is a plain statement that stages nothing), leave it and say so in "kept", with the block's number and one plain sentence of why.

If a tell is there because the script lacks something only the editor can supply (a specific, a source, a real opinion), do not invent it: leave the block as it is and say so in "flags", one plain sentence each, naming the block.

Reply with JSON only, no code fence: {"blocks": [{"n": 1, "text": "..."}, {"n": 2, "text": "..."}], "kept": [{"block": 2, "why": "..."}], "flags": []} with every spoken block, in order. "kept" and "flags" are [] when there is nothing to say."""


# -- the lint -----------------------------------------------------------------------------------------
def lint(spoken: list[str]) -> dict[str, Any]:
    """The skill's scanner on a script's spoken blocks (never a played clip's own words): {"hard": [{"id", "cat", "block",
    "match", "fix"}], "strong": the same for strong tells, "measures": the limits it is outside of, as sentences,
    "words"}. `block` counts from 1."""
    lines = [(i, audit_lint.norm(t)) for i, t in enumerate(spoken, 1) if t.strip()]
    hits = audit_lint.run_patterns(lines, PATTERNS, 2) if lines else []
    m = audit_lint.measures(lines) if lines else {"spoken_words": 0}

    def rows(sev: int) -> list[dict[str, Any]]:
        return [{"id": h["id"], "cat": h["cat"], "block": x["line"], "match": x["match"].strip(), "fix": h["fix"]} for h in hits if h["sev"] == sev for x in h["hits"]]

    return {"hard": rows(1), "strong": rows(2), "measures": audit_lint.judge(m, LIMITS) if lines else [], "words": m["spoken_words"]}


def summary(report: dict[str, Any]) -> str:
    """A lint in a few words, for the job history."""
    h, s = len(report["hard"]), len(report["strong"])
    if not h and not s:
        return "clean"
    return ", ".join(x for x in (f"{h} hard ban{'s' if h != 1 else ''}" if h else "", f"{s} strong tell{'s' if s != 1 else ''}" if s else "") if x)


def excused(report: dict[str, Any], kept: Optional[dict[int, str]]) -> list[dict[str, Any]]:
    """The hard-ban hits the auditing model kept on purpose and may keep: a loose family's, in a block it named."""
    return [h for h in report["hard"] if h["cat"] in LOOSE and h["block"] in (kept or {})]


def hard_problems(report: dict[str, Any], kept: Optional[dict[int, str]] = None) -> list[str]:
    """The hard bans as failed checks, in the words the writer is sent back with. `kept` is what the auditing model
    kept on purpose ({block: why}); see `excused`."""
    out: list[str] = []
    let = excused(report, kept)
    for h in [h for h in report["hard"] if h not in let][:4]:
        fix = f" {h['fix']}" if h["fix"] else ""
        out.append(f'Block {h["block"]} uses "{h["match"][:80]}", a shape the house bans because it sounds machine-written.{fix}'.strip())
    return out


# -- the fact freeze ----------------------------------------------------------------------------------
def frozen(before: str, after: str) -> str:
    """Why a reworded block may not stand, or "": its figures are the same, every name it had is still there and it
    has no name of its own. A name is what rewrite.fixed_words calls one (a capital that does not open a sentence),
    so a stress word in ALL CAPS counts and must be kept too."""
    if rewrite._digits(before) != rewrite._digits(after):
        return "a figure changed"
    had, has = rewrite.fixed_words(before) - _I, set(rewrite.words(after))
    lost = sorted(had - has)
    if lost:
        return f'"{lost[0]}" was dropped'
    new = sorted(rewrite.fixed_words(after) - _I - set(rewrite.words(before)))
    if new:
        return f'"{new[0]}" was added'
    return ""


# -- the pass -----------------------------------------------------------------------------------------
def messages(items: list[dict[str, Any]], clips: dict[int, dict[str, Any]], report: dict[str, Any]) -> list[dict[str, Any]]:
    """The request: the script's blocks in order (a played clip in its place, for the joins), each spoken block with
    its number and word count, and what the scanner found."""
    rows: list[dict[str, Any]] = []
    n = 0
    for i in items:
        if i["kind"] == "clip":
            c = clips.get(i["n"]) or {}
            rows.append({"clip": f"a played recording, not to be changed or returned: {c.get('who') or 'someone'} says “{c.get('said') or ''}”"})
        else:
            n += 1
            rows.append({"n": n, "words": len(rewrite.words(i["text"])), "text": i["text"]})
    found = [{"block": h["block"], "found": h["match"], "kind": h["id"]} for h in report["hard"] + report["strong"]]
    return [{"role": "system", "content": PROMPT}, {"role": "user", "content": json.dumps({"script": rows, "lint": found}, ensure_ascii=False)}]


def parse(text: str, count: int) -> tuple[list[str], list[str], dict[int, str]]:
    """The reply -> (the spoken blocks' texts in order, the flags for the editor, what it kept on purpose as
    {block: why}). Raises ModelError when it is not
    the shape asked for, or not one text per block."""
    bad = openrouter.ModelError("The audit's reply was not in the expected format.")
    try:
        raw = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip()))
    except ValueError:
        raise bad from None
    rows = raw.get("blocks") if isinstance(raw, dict) else None
    if not isinstance(rows, list) or len(rows) != count:
        raise bad
    out: list[str] = []
    for r in rows:
        body = r if isinstance(r, str) else r.get("text") if isinstance(r, dict) else None
        if not isinstance(body, str) or not body.strip():
            raise bad
        out.append(rewrite.say_dates(" ".join(body.split())))
    flags = raw.get("flags") if isinstance(raw.get("flags"), list) else []
    kept: dict[int, str] = {}
    for k in raw.get("kept") if isinstance(raw.get("kept"), list) else []:
        if isinstance(k, dict) and isinstance(k.get("block"), int) and not isinstance(k["block"], bool) and isinstance(k.get("why"), str) and k["why"].strip():
            kept[k["block"]] = " ".join(k["why"].split())[:240]
    return out, [" ".join(str(f).split())[:240] for f in flags if isinstance(f, str) and f.strip()][:MOST_FLAGS], kept


def items_of(r: dict[str, Any]) -> Optional[list[dict[str, Any]]]:
    """A draft (rewrite.run's result) back as its blocks with their texts; None when the two do not line up."""
    texts, blocks = r["script"].split("\n\n"), list(r.get("blocks") or [])
    if len(texts) != len(blocks) or not blocks:
        return None
    return [dict(x) if x.get("kind") == "clip" else dict(x, text=t) for x, t in zip(blocks, texts)]


def run(b: dict[str, Any], r: dict[str, Any], model: str) -> dict[str, Any]:
    """Audit a draft that passed its checks. `b` is the breakdown the writer was given (research and editor's notes
    in it) and `r` is rewrite.run's result. Returns `r`, with the audited script in it when that is the better one,
    plus "audit": {"ran", "cost", "tokens_in", "tokens_out", "blocks", "changed", "used", "why", "before", "after",
    "measures", "flags", "kept": the hard-ban hits left in on purpose, each with its reason}. Whatever script stands, a hard ban left in it is added to "problems".

    The audit's cost is in "audit", never added to r["cost"] (the stage has already counted that). A call that
    cannot be made or a reply that cannot be read costs the draft nothing: it stands as written, and `why` says so."""
    note: dict[str, Any] = {"ran": False, "cost": 0.0, "tokens_in": 0, "tokens_out": 0, "blocks": 0, "changed": 0, "used": False, "why": "",
                            "before": "", "after": "", "measures": [], "flags": [], "kept": []}
    items = items_of(r) if r.get("script") else None
    if items is None:
        return dict(r, audit=dict(note, why="the draft's blocks could not be read back"))
    if not READY:
        return dict(r, audit=dict(note, why="the auditor's pattern file is missing from this copy of the app"))
    spoken = [i for i in items if i["kind"] != "clip"]
    before = lint([i["text"] for i in spoken])
    note.update(blocks=len(spoken), before=summary(before), after=summary(before), measures=before["measures"])

    kept: dict[int, str] = {}

    def left_in(report: dict[str, Any]) -> list[str]:
        return [f'block {h["block"]}, "{h["match"][:60]}": {kept[h["block"]]}' for h in excused(report, kept)]

    def stands(report: dict[str, Any], **more: Any) -> dict[str, Any]:
        """The draft as the writer wrote it."""
        return dict(r, problems=list(r.get("problems") or []) + hard_problems(report, kept), audit=dict(note, kept=left_in(report), **more))

    p = rewrite.plan(b)
    tics = list(b.get("creator_tics") or [])
    facts = list(b.get("research") or []) if p["mode"] in ("expand", "present") else []
    try:
        reply = openrouter.chat({"model": model, "temperature": 0.3, "messages": messages(items, {c["n"]: c for c in p["clips"]}, before)})
    except openrouter.ModelError as e:
        return stands(before, cost=float(getattr(e, "cost", 0.0) or 0.0), why=f"the audit could not be made ({e})")
    note.update(ran=True, cost=reply["cost"], tokens_in=reply["tokens_in"], tokens_out=reply["tokens_out"])
    try:
        texts, flags, kept = parse(reply["text"], len(spoken))
    except openrouter.ModelError as e:
        return stands(before, why=str(e))
    note["flags"] = flags
    # block by block: a rewording that moved a name or a figure is put back
    new_items, changed, put_back = [], 0, []
    said = iter(texts)
    for i in items:
        if i["kind"] == "clip":
            new_items.append(i)
            continue
        t = next(said)
        if t != i["text"]:
            why = frozen(rewrite.say_dates(i["text"]), t)  # a date's ending is not a changed figure
            if why:
                put_back.append(why)
                t = i["text"]
            else:
                changed += 1
        new_items.append(dict(i, text=t))
    back = f" ({len(put_back)} block{'s' if len(put_back) != 1 else ''} put back as written: {put_back[0]})" if put_back else ""
    if not changed:
        return stands(before, why=("nothing needed changing" if not put_back else "its rewording moved a name or a figure") + back)
    # the mix must pass what the draft passed, and lint no worse
    got = rewrite.check_present(new_items, p, tics, facts) if p["mode"] == "present" else rewrite.check(new_items, p, tics, facts)
    after = lint([i["text"] for i in new_items if i["kind"] != "clip"])
    if got["problems"]:
        return stands(before, why=f"its rewording failed the draft's own checks. {got['problems'][0]}")
    worse = len(after["hard"]) > len(before["hard"]) or len(after["hard"]) + len(after["strong"]) > len(before["hard"]) + len(before["strong"])
    if worse:
        return stands(before, why=f"its rewording linted worse ({summary(after)}) than the draft ({summary(before)})")
    note.update(changed=changed, used=True, after=summary(after), measures=after["measures"], why=back.strip(), kept=left_in(after))
    return dict(r, script=rewrite.script_text(new_items, p["clips"]), problems=hard_problems(after, kept), match=got["match"], seconds=got["seconds"],
                used=got["used"], short=got["short"], audit=note)
