"""The local voice's worker: Qwen3-TTS, loaded once, then one take per request for as long as the engine keeps it.

NOT part of the engine and never imported by it: this file is run by the Python of the separate Qwen environment
(the `qwen_python` setting), which has torch and qwen-tts. The engine (localvoice.py) starts it, talks to it in
JSON lines over its pipes and ends it. Everything stays on this PC: the model is read from its folder on disk.

    python qwen_worker.py [model folder]

First line out: {"ready": true, "load_s": 12.9, "model": "<folder>"} or {"ready": false, "kind": ..., "error": ...}.
Then one line in, one line out:
    in   {"id": 1, "op": "say", "text": "...", "prompt": "<V09.pt>", "out": "<take.wav>", "max_seconds": 30, "seed": 7}
    out  {"id": 1, "ok": true, "seconds": 5.2, "compute_s": 14.1, "capped": false, "vram_gb": 5.1}
         {"id": 1, "ok": false, "kind": "oom" | "prompt" | "error", "error": "..."}
    in   {"op": "quit"}
`kind` is what the engine words its message from: "model" (not on this PC), "gpu" (no usable graphics card),
"oom" (the card is full), "prompt" (the voice file cannot be read), "error" (anything else).
"""
import glob
import json
import os
import sys
import time

os.environ.setdefault("HF_HUB_OFFLINE", "1")
MODEL = "models--Qwen--Qwen3-TTS-12Hz-1.7B-Base"
TOKENS_PER_SECOND = 12.5  # the model's audio code rate: what `max_seconds` is turned into

out = sys.stdout
sys.stdout = sys.stderr  # whatever a library prints must not land among the answers


def say(msg):
    out.write(json.dumps(msg) + "\n")
    out.flush()


def model_folder():
    """The model's snapshot folder in the Hugging Face cache on this PC, or None."""
    if len(sys.argv) > 1 and sys.argv[1]:
        return sys.argv[1] if os.path.isdir(sys.argv[1]) else None
    hub = os.environ.get("HF_HUB_CACHE") or os.path.join(os.environ.get("HF_HOME") or os.path.expanduser(r"~\.cache\huggingface"), "hub")
    found = sorted(glob.glob(os.path.join(hub, MODEL, "snapshots", "*")))
    return found[-1] if found else None


def kind_of(e):
    low = f"{type(e).__name__} {e}".lower()
    return "oom" if "out of memory" in low or "outofmemory" in low else "error"


def main():
    t0 = time.time()
    folder = model_folder()
    if folder is None:
        return say({"ready": False, "kind": "model", "error": f"{MODEL} is not in the Hugging Face cache"})
    try:
        import numpy as np
        import soundfile as sf
        import torch
        from qwen_tts import Qwen3TTSModel
        if not torch.cuda.is_available():
            return say({"ready": False, "kind": "gpu", "error": "torch finds no CUDA graphics card"})
        model = Qwen3TTSModel.from_pretrained(folder, device_map="cuda:0", dtype=torch.bfloat16, attn_implementation="sdpa")
    except Exception as e:  # said in one line: the engine turns it into plain words
        return say({"ready": False, "kind": kind_of(e), "error": f"{type(e).__name__}: {e}"[:600]})
    say({"ready": True, "load_s": round(time.time() - t0, 1), "model": folder})
    prompts = {}
    for line in sys.stdin:
        try:
            req = json.loads(line)
        except ValueError:
            continue
        if req.get("op") == "quit":
            return
        try:
            path = req["prompt"]
            if path not in prompts:
                try:
                    prompts[path] = torch.load(path, weights_only=False)
                except Exception as e:
                    say({"id": req.get("id"), "ok": False, "kind": "prompt", "error": f"{type(e).__name__}: {e}"[:600]})
                    continue
            seed = req.get("seed")
            torch.manual_seed(int(seed) if seed is not None else int.from_bytes(os.urandom(4), "little"))
            limit = max(25, int(float(req.get("max_seconds") or 48) * TOKENS_PER_SECOND))
            t = time.time()
            wavs, sr = model.generate_voice_clone(text=req["text"], language="English", voice_clone_prompt=prompts[path], max_new_tokens=limit)
            wav = np.asarray(wavs[0], dtype=np.float32)
            os.makedirs(os.path.dirname(req["out"]) or ".", exist_ok=True)
            sf.write(req["out"], wav, sr, subtype="PCM_16")
            seconds = len(wav) / sr
            say({"id": req.get("id"), "ok": True, "seconds": round(seconds, 2), "compute_s": round(time.time() - t, 1),
                 "capped": seconds >= limit / TOKENS_PER_SECOND - 0.3, "vram_gb": round(torch.cuda.max_memory_allocated() / 1e9, 2)})
        except Exception as e:
            kind = kind_of(e)
            if kind == "oom":
                torch.cuda.empty_cache()
            say({"id": req.get("id"), "ok": False, "kind": kind, "error": f"{type(e).__name__}: {e}"[:600]})


if __name__ == "__main__":
    main()
