"""The word check's listener: faster-whisper on the processor (the graphics card stays free for the voice), loaded
once, then one transcript per request.

NOT part of the engine and never imported by it: run by the Python of an environment that has faster-whisper (the
`whisper_python` setting). Same JSON-lines talk as qwen_worker.py. The model is read from its folder on disk.

    python whisper_worker.py [model name, default medium.en]

First line out: {"ready": true, "load_s": 3.1, "model": "<folder>"} or {"ready": false, "kind": "model", "error": ...}.
    in   {"id": 1, "op": "hear", "file": "<take.wav>"}
    out  {"id": 1, "ok": true, "text": "...", "compute_s": 2.4}   or   {"id": 1, "ok": false, "kind": "error", "error": "..."}
"""
import glob
import json
import os
import sys
import time

os.environ.setdefault("HF_HUB_OFFLINE", "1")

out = sys.stdout
sys.stdout = sys.stderr


def say(msg):
    out.write(json.dumps(msg) + "\n")
    out.flush()


def main():
    t0 = time.time()
    name = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] else "medium.en"
    hub = os.environ.get("HF_HUB_CACHE") or os.path.join(os.environ.get("HF_HOME") or os.path.expanduser(r"~\.cache\huggingface"), "hub")
    found = [name] if os.path.isdir(name) else sorted(glob.glob(os.path.join(hub, f"models--Systran--faster-whisper-{name}", "snapshots", "*")))
    if not found:
        return say({"ready": False, "kind": "model", "error": f"faster-whisper {name} is not in the Hugging Face cache"})
    try:
        from faster_whisper import WhisperModel
        model = WhisperModel(found[-1], device="cpu", compute_type="int8")
    except Exception as e:
        return say({"ready": False, "kind": "error", "error": f"{type(e).__name__}: {e}"[:600]})
    say({"ready": True, "load_s": round(time.time() - t0, 1), "model": found[-1]})
    for line in sys.stdin:
        try:
            req = json.loads(line)
        except ValueError:
            continue
        if req.get("op") == "quit":
            return
        try:
            t = time.time()
            segs, _info = model.transcribe(req["file"], language="en", beam_size=5, condition_on_previous_text=False)
            say({"id": req.get("id"), "ok": True, "text": " ".join(s.text.strip() for s in segs), "compute_s": round(time.time() - t, 1)})
        except Exception as e:
            say({"id": req.get("id"), "ok": False, "kind": "error", "error": f"{type(e).__name__}: {e}"[:600]})


if __name__ == "__main__":
    main()
