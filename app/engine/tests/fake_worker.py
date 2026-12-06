"""A stand-in for qwen_worker.py and whisper_worker.py, run by the tests' own Python: same JSON lines, no model.

    python fake_worker.py <plan.json>

The plan says what to answer: {"ready": {...} (the first line; default ready), "say": [...], "hear": [...]}. Each
"say" request takes the next entry of `say` (the last one again when they run out): "ok", "die" (exit without
answering), "hang" (never answer), "oom", "error", "silent", "capped", "short", "abrupt" (the audio stops dead at
speech level), "open" (the file ends while there is still sound). Each "hear" request answers with the next entry
of `hear` (the words the listener "heard"). How far through the lists it
is lives in <plan.json>.n, so a worker that was started again carries on where the last one stopped.
"""
import json
import math
import os
import struct
import sys
import time
import wave

RATE = 24000


def tone(path, seconds, kind):
    """Something shaped like a take: 120 ms of quiet, a tone at speech level, a decaying end, 100 ms of silence."""
    n = int(seconds * RATE)
    lead, tail = int(0.12 * RATE), int(0.10 * RATE)
    fade = int(0.15 * RATE)
    out = []
    for i in range(n):
        level = 0.0 if kind == "silent" or i < lead else 0.25
        if kind in ("ok", "capped", "short") and i >= n - tail:
            level = 0.0
        elif kind in ("ok", "capped", "short") and i >= n - tail - fade:
            level *= ((n - tail - i) / fade) ** 3
        elif kind == "abrupt" and i >= n - tail:
            level = 0.0
        elif kind == "open" and i >= n - fade:
            level = 0.01
        out.append(int(32767 * level * math.sin(2 * math.pi * 180 * i / RATE)))
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(struct.pack(f"<{len(out)}h", *out))


def main():
    plan_path = sys.argv[1]
    plan = json.load(open(plan_path, encoding="utf-8"))

    def step(kind):
        """The next planned answer of this kind."""
        try:
            at = json.load(open(plan_path + ".n", encoding="utf-8"))
        except (OSError, ValueError):
            at = {}
        i = at.get(kind, 0)
        at[kind] = i + 1
        json.dump(at, open(plan_path + ".n", "w", encoding="utf-8"))
        items = plan.get(kind) or ["ok"]
        return items[min(i, len(items) - 1)]

    def say(msg):
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()

    time.sleep(float(plan.get("load_s", 0)))
    ready = plan.get("ready", {"ready": True, "load_s": 0.0, "model": "fake"})
    say(ready)
    if not ready.get("ready"):
        return
    for line in sys.stdin:
        req = json.loads(line)
        if req.get("op") == "quit":
            return
        if req.get("op") == "hear":
            say({"id": req["id"], "ok": True, "text": step("hear"), "compute_s": 0.0})
            continue
        how = step("say")
        if how == "die":
            os._exit(3)
        if how == "hang":
            time.sleep(3600)
        if how in ("oom", "error"):
            say({"id": req["id"], "ok": False, "kind": how, "error": "CUDA out of memory" if how == "oom" else "RuntimeError: boom"})
            continue
        words = len(req["text"].split())
        seconds = float(req["max_seconds"]) if how == "capped" else 0.05 * words if how == "short" else 0.3 * words + 0.4
        tone(req["out"], seconds, how)
        say({"id": req["id"], "ok": True, "seconds": round(seconds, 2), "compute_s": 0.01, "capped": how == "capped", "vram_gb": 0.0,
             "text": req["text"], "prompt": req["prompt"]})


if __name__ == "__main__":
    main()
