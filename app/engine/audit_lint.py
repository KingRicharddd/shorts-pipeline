#!/usr/bin/env python3
"""AI Auditor lint: find AI-sounding writing in a spoken-word script.

Usage:
    python audit_lint.py SCRIPT [--all] [--json] [--verbose] [--min-sev N] [--patterns FILE]

SCRIPT      a .md or .txt script. By default only the spoken lines are audited:
            headings, "> notes", list items, tables, code blocks, the header
            block before the first "---" and non-script sections (description,
            capture list, sources, ...) are skipped. Use --all to audit every line.
--json      machine-readable output.
--verbose   also list the lines for severity-3 hits that are within budget.
--min-sev   only report patterns at this severity or worse (1 = hard ban,
            2 = strong tell, 3 = fine once, a tell when it repeats). Default 3.

Exit code: 0 clean, 1 if any severity-1 hit or any failed measure, 2 on usage error.

The linter finds candidates. It cannot hear. Every hit still needs a human-ear
judgement by the auditor, and a clean lint is not a pass on its own.
"""
import argparse
import json
import re
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

NON_SCRIPT_HEADING = re.compile(
    r"^\W*(?:\d+[.)]\s*)?(?:youtube |video |draft |launch-day |launch day )*"
    r"(description|caption|tags?|hashtags?|capture list|footage|sources?|"
    r"verified|fact-?check|needs .* ok|notes?|research|thumbnail|titles?|metadata|"
    r"seo|changelog|change log|audit report|b-?roll list)\b", re.I)
META_LINE = re.compile(
    r"^(?:description|tags?|titles?|caption|hashtags?|pinned comment|thumbnail|b-?roll)\s*:"
    r"|^\*\*[^*]*(?:youtube|tiktok|instagram|shorts|facebook|threads|bluesky)[^*]*\*\*", re.I)

FULL_FORMS = [
    r"do not", r"does not", r"did not", r"is not", r"are not", r"was not", r"were not",
    r"can ?not", r"will not", r"would not", r"should not", r"could not", r"have not",
    r"has not", r"had not", r"it is", r"that is", r"there is", r"here is", r"what is",
    r"who is", r"he is", r"she is", r"you are", r"we are", r"they are", r"i am",
    r"i have", r"you have", r"we have", r"they have", r"i will", r"you will",
    r"we will", r"they will", r"it will", r"that will", r"i would", r"you would",
    r"let us", r"it has",
]
FULL_RE = re.compile(r"\b(" + "|".join(FULL_FORMS) + r")\b", re.I)
CONTRACTION_RE = re.compile(
    r"\b\w+(?:n't|'re|'ve|'ll|'d|'m)\b|\b(?:it|that|there|here|what|who|he|she|let|"
    r"how|where|when|why|one|everybody|nobody|something|nothing|everything)'s\b", re.I)


def norm(text: str) -> str:
    return (text.replace("’", "'").replace("‘", "'")
                .replace("“", '"').replace("”", '"'))


def spoken_lines(raw: str, audit_all: bool):
    """Yield (line_no, text) for lines that are read aloud."""
    lines = norm(raw).splitlines()
    out = []
    in_code = False
    skipping_section = False
    seen_heading = False
    has_rule = any(l.strip() == "---" for l in lines[1:])
    header_done = not has_rule
    for i, line in enumerate(lines, 1):
        s = line.strip()
        if audit_all:
            if s:
                out.append((i, s))
            continue
        if s.startswith("```"):
            in_code = not in_code
            continue
        if in_code or not s:
            continue
        if s == "---":
            header_done = True
            continue
        if re.match(r"^#{1,6}\s", s):
            seen_heading = True
            title = s.lstrip("#").strip()
            skipping_section = bool(NON_SCRIPT_HEADING.search(title)) and not re.search(r"\bscripts?\b", title, re.I)
            if seen_heading and not header_done and len(out) == 0:
                pass
            continue
        if not header_done and i > 1 and has_rule:
            # header/metadata block before the first rule
            continue
        if skipping_section:
            continue
        if s[0] in ">|" or re.match(r"^([-*+]|\d+[.)])\s", s):
            continue
        if re.match(r"^\*\*[^*]{1,60}:?\*\*:?\s*$", s):
            continue
        if re.match(r"^[#@]\w+(\s+#\w+)*$", s) or META_LINE.match(s):
            continue
        s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)     # links
        s = re.sub(r"[*_`]{1,3}", "", s)                   # emphasis marks
        out.append((i, s))
    return out


def split_sentences(text: str):
    text = re.sub(r"\s+", " ", text.replace("…", "..."))
    parts = re.split(r"(?<=[.!?])[\"')\]]*\s+(?=[\"'(\[]?[A-Z0-9])", text)
    return [p.strip() for p in parts if re.search(r"[A-Za-z]", p)]


def wc(s: str) -> int:
    return len(re.findall(r"[A-Za-z0-9][A-Za-z0-9'\-]*", s))


def run_patterns(lines, patterns, min_sev):
    hits = []
    for p in patterns:
        if p.get("sev", 2) > min_sev:
            continue
        flags = re.I if p.get("i", True) else 0
        try:
            rx = re.compile(p["re"], flags)
        except re.error as e:
            print(f"bad pattern {p['id']}: {e}", file=sys.stderr)
            continue
        found = []
        for no, text in lines:
            for m in rx.finditer(text):
                a, b = max(0, m.start() - 45), min(len(text), m.end() + 45)
                found.append({"line": no, "match": m.group(0),
                              "context": ("..." if a else "") + text[a:b] + ("..." if b < len(text) else "")})
        if found:
            hits.append({"id": p["id"], "cat": p.get("cat", ""), "sev": p.get("sev", 2),
                         "allow": p.get("allow", 0), "why": p.get("why", ""),
                         "fix": p.get("fix", ""), "count": len(found), "hits": found})
    return hits


def measures(lines):
    paras = [t for _, t in lines]
    text = " ".join(paras)
    words = wc(text)
    sents = split_sentences(text)
    lens = [wc(s) for s in sents] or [0]
    per_k = lambda n: round(n * 1000 / max(words, 1), 1)

    full = FULL_RE.findall(text)
    contr = CONTRACTION_RE.findall(text)
    rate = round(100 * len(contr) / max(len(contr) + len(full), 1))

    mean = statistics.mean(lens)
    sd = statistics.pstdev(lens) if len(lens) > 1 else 0
    cv = round(sd / mean, 2) if mean else 0
    short = [s for s, n in zip(sents, lens) if n <= 4]
    longest_flat = run = 1
    flat_end = 0
    for idx, (a, b) in enumerate(zip(lens, lens[1:]), 1):
        run = run + 1 if abs(a - b) <= 3 else 1
        if run > longest_flat:
            longest_flat, flat_end = run, idx
    flat_start = sents[flat_end - longest_flat + 1][:70] if longest_flat > 1 and sents else ""

    # paragraph that ends on a short "mic-drop" sentence
    drops = []
    for no, t in lines:
        ss = split_sentences(t)
        if len(ss) >= 3 and wc(ss[-1]) <= 6 and wc(ss[-2]) >= 10:
            drops.append({"line": no, "match": ss[-1]})
    multi = [1 for _, t in lines if len(split_sentences(t)) >= 3]

    # same opener on back-to-back sentences
    opener_runs = []
    first = [re.sub(r"[^a-z']", "", (s.split() or [""])[0].lower()) for s in sents]
    r = 1
    for a, b in zip(first, first[1:]):
        r = r + 1 if a == b and a else 1
        if r == 3:
            opener_runs.append(a)

    # share of sentences that open on a plain spoken joiner (And / So / But ...)
    joiners = {"and", "so", "but", "now", "plus", "or", "because", "then", "also"}
    joined = sum(1 for f in first if f in joiners)
    joiner_pct = round(100 * joined / max(len(sents), 1))

    triplets = re.findall(r"\b[\w'\-]+(?: [\w'\-]+){0,3}, [\w'\-]+(?: [\w'\-]+){0,3},? and [\w'\-]+", text)
    q_then_short = re.findall(r"[^.!?]{2,40}\?\s+[A-Z][^.!?]{0,45}[.!]", text)
    first_person = len(re.findall(r"\b(I|I'm|I've|I'd|I'll|me|my|we|we're|our)\b", text))
    second_person = len(re.findall(r"\b(you|you're|you've|you'll|you'd|your)\b", text, re.I))
    digits = len(re.findall(r"\b\d[\d,.]*%?", text))

    m = {
        "spoken_words": words,
        "sentences": len(sents),
        "contraction_rate_pct": rate,
        "full_forms": sorted({f.lower() for f in full}),
        "full_form_count": len(full),
        "sentence_len_mean": round(mean, 1),
        "sentence_len_cv": cv,
        "sentence_len_max": max(lens),
        "fragments_per_1000w": per_k(len(short)),
        "fragments": short[:25],
        "longest_same_length_run": longest_flat,
        "same_length_run_starts": flat_start,
        "mic_drop_paragraph_pct": round(100 * len(drops) / max(len(multi), 1)),
        "mic_drops": drops[:25],
        "triplets_per_1000w": per_k(len(triplets)),
        "triplets": triplets[:25],
        "question_then_short_answer_per_1000w": per_k(len(q_then_short)),
        "question_then_short_answer": q_then_short[:25],
        "same_opener_runs": opener_runs,
        "joiner_opener_pct": joiner_pct,
        "first_person_per_1000w": per_k(first_person),
        "second_person_per_1000w": per_k(second_person),
        "numbers_per_1000w": per_k(digits),
    }
    return m


def judge(m, limits):
    fails = []
    def chk(key, op, label):
        lim = limits.get(key)
        if lim is None:
            return
        v = m[key]
        bad = v < lim if op == "min" else v > lim
        if bad:
            fails.append(f"{label}: {v} ({'needs at least' if op == 'min' else 'limit'} {lim})")
    if m["spoken_words"] >= 120:
        chk("contraction_rate_pct", "min", "Contraction rate %")
        chk("sentence_len_cv", "min", "Sentence length variety (cv)")
        chk("fragments_per_1000w", "max", "Fragments per 1000 words")
        chk("mic_drop_paragraph_pct", "max", "Paragraphs ending on a short punch line %")
        chk("triplets_per_1000w", "max", "Lists of three per 1000 words")
        chk("question_then_short_answer_per_1000w", "max", "Question-then-answer reveals per 1000 words")
        chk("longest_same_length_run", "max", "Longest run of same-length sentences")
        chk("sentence_len_max", "max", "Longest sentence (words)")
        chk("joiner_opener_pct", "min", "Sentences opening on And/So/But %")
    return fails


def main():
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("script")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--min-sev", type=int, default=3)
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--patterns", default=str(HERE / "patterns.json"))
    a = ap.parse_args()

    try:
        raw = Path(a.script).read_text(encoding="utf-8-sig")
        cfg = json.loads(Path(a.patterns).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    lines = spoken_lines(raw, a.all)
    hits = run_patterns(lines, cfg["patterns"], a.min_sev)
    m = measures(lines)
    fails = judge(m, cfg.get("limits", {}))
    words = max(m["spoken_words"], 1)

    over = []
    for h in hits:
        allowed = h["allow"] * words / 1000.0 if h["allow"] else 0
        floor = (2 if h["allow"] else 1) if h["sev"] == 3 else 0
        h["over_budget"] = h["sev"] == 1 or h["count"] > max(allowed, floor)
        if h["over_budget"]:
            over.append(h)
    sev1 = sum(h["count"] for h in hits if h["sev"] == 1)
    sev2 = sum(h["count"] for h in hits if h["sev"] == 2)
    verdict = "FAIL" if (sev1 or fails) else ("REVIEW" if over else "CLEAN")

    if a.json:
        print(json.dumps({"verdict": verdict, "measures": m, "failed_measures": fails,
                          "hits": hits}, indent=1))
        return 1 if verdict == "FAIL" else 0

    out = sys.stdout
    try:
        out.reconfigure(encoding="utf-8")
    except Exception:
        pass
    print(f"AI AUDITOR LINT  {Path(a.script).name}")
    print(f"Audited {m['spoken_words']} spoken words in {m['sentences']} sentences "
          f"({len(lines)} spoken lines). Check that count against the script's own.")
    print(f"VERDICT: {verdict}   hard bans: {sev1}   strong tells: {sev2}   "
          f"failed measures: {len(fails)}\n")
    print("MEASURES")
    for k in ("contraction_rate_pct", "sentence_len_mean", "sentence_len_cv", "sentence_len_max",
              "longest_same_length_run", "fragments_per_1000w", "mic_drop_paragraph_pct",
              "triplets_per_1000w", "question_then_short_answer_per_1000w",
              "joiner_opener_pct", "first_person_per_1000w", "second_person_per_1000w", "numbers_per_1000w"):
        print(f"  {k:40} {m[k]}")
    if m["full_forms"]:
        print(f"  uncontracted ({m['full_form_count']}): {', '.join(m['full_forms'])}")
    if m["longest_same_length_run"] >= 5:
        print(f"  same-length run starts at: {m['same_length_run_starts']}...")
    if m["same_opener_runs"]:
        print(f"  3+ sentences in a row starting with: {', '.join(m['same_opener_runs'])}")
    for label, key in (("fragments", "fragments"), ("lists of three", "triplets"),
                       ("question then short answer", "question_then_short_answer")):
        if m[key]:
            print(f"  {label}: " + " | ".join(m[key][:8]))
    if m["mic_drops"]:
        print("  paragraph-end punch lines: " +
              " | ".join(f"L{d['line']} {d['match']}" for d in m["mic_drops"][:8]))
    if fails:
        print("\nFAILED MEASURES")
        for f in fails:
            print(f"  - {f}")
    print("\nHITS (worst first)")
    if not hits:
        print("  none")
    quiet = [h for h in hits if not h["over_budget"]]
    for h in sorted(hits, key=lambda h: (h["sev"], -h["count"])):
        if not h["over_budget"] and not a.verbose:
            continue
        flag = "" if h["over_budget"] else "  (within budget, check by ear)"
        print(f"\n[sev {h['sev']}] {h['id']}  x{h['count']}  ({h['cat']}){flag}")
        if h["why"]:
            print(f"   why: {h['why']}")
        if h["fix"]:
            print(f"   fix: {h['fix']}")
        for x in h["hits"][:12]:
            print(f"   L{x['line']}: {x['context']}")
        if h["count"] > 12:
            print(f"   ... and {h['count'] - 12} more")
    if quiet and not a.verbose:
        print("\nWITHIN BUDGET (fine once or twice, still check by ear; --verbose lists the lines)")
        print("  " + ", ".join(f"{h['id']} x{h['count']}" for h in quiet))
    return 1 if verdict == "FAIL" else 0


if __name__ == "__main__":
    sys.exit(main())
