"""First-run data. Channels always; sample jobs across the board with --demo."""
from __future__ import annotations

import time

from . import house
from .samples import REWRITES
from .stages import STAGES, make_master, make_shots, split_chunks
from .store import Store

STUCK_NOTE = 'Shot 4: no clip found for "solo lobby screen"'


def _history(stage_reached: int) -> list[str]:
    """History lines a job would have collected by the time it reached `stage_reached` (waiting or queued there)."""
    lines = ["Picked from the scan"]
    for st in STAGES[1:stage_reached]:
        lines += [f"{st.name} started", f"{st.name} finished"]
        if st.id == 2:
            lines.append("Script approved")
    return lines


def _write_history(store: Store, job_id: int, lines: list[str]) -> None:
    now = time.time()
    for i, text in enumerate(lines):
        at = time.strftime("%H:%M:%S", time.localtime(now - (len(lines) - i) * 45))
        store.add_history(job_id, text, at=at)


def _add_job(store: Store, title: str, channel: str, multiple: float, stage: int, status: str, progress: float,
             *, script: bool = False, chunks_ready: int = -1, master: bool = False, shots: bool = False,
             note: str = "", history: list[str] | None = None) -> int:
    text = REWRITES[0] if script else ""
    jid = store.create_job(title, channel, multiple, stage=stage, status=status, progress=progress, note=note, script=text)
    if chunks_ready >= 0:
        parts = split_chunks(text)
        store.replace_chunks(jid, parts)
        for i in range(min(chunks_ready, len(parts))):
            store.update_chunk(jid, i, status="ready", progress=100, take=1)
    if master:
        store.update_job(jid, master=make_master(jid, len(text.split())))
    if shots:
        seconds = make_master(jid, len(text.split()))["seconds"]
        store.update_job(jid, shots=make_shots(jid, seconds, "IGN"))
    if history:
        _write_history(store, jid, history)
    return jid


def seed(store: Store, demo: bool) -> None:
    with store.tx():
        for name, handle, cid, subs, role in house.get()["channels"]:  # the starting set: see house.py
            store.add_channel(name, handle, cid, subs, role)
        if demo:
            _seed_demo_jobs(store)
        store.set_setting("seeded", "1")


def _seed_demo_jobs(store: Store) -> None:
    n_chunks = len(split_chunks(REWRITES[0]))

    # Waiting at review: everything the earlier stages produce is there.
    _add_job(store, "Studio confirms sequel is single-player", "JorRaptor", 4.2, 8, "waiting", 100,
             script=True, chunks_ready=n_chunks, master=True, shots=True,
             history=_history(8) + ["Ready for your review, waiting for your OK"])

    # Stuck at footage: shot 4 has no clip. Shots 1 to 3 were found before it failed.
    jid = _add_job(store, "Extraction shooter adds solo queue", "Moxsy", 3.6, 6, "stuck", 60,
                   script=True, chunks_ready=n_chunks, master=True, shots=True, note=STUCK_NOTE,
                   history=_history(6) + ["Footage started", f"Footage failed: {STUCK_NOTE}"])
    job = store.job(jid)
    assert job is not None
    shots = job["shots"]
    shots[3]["missing"] = True
    store.update_job(jid, shots=shots)

    # Mid-voice: two chunks done, the rest still to do. Queued, so it picks up where it left off when Start is on.
    _add_job(store, "Open-world RPG slips to 2027", "Luke Stephens", 5.1, 3, "queued", 100.0 * 2 / n_chunks,
             script=True, chunks_ready=2, history=_history(3))

    # Waiting at the script gate.
    _add_job(store, "Looter update nerfs the best build", "Legendary Drops", 2.9, 2, "waiting", 100,
             script=True, history=_history(2) + ["Script started", "Pretend rewrite written (version 1)", "Script finished", "Script ready, waiting for your OK"])

    # In breakdown.
    _add_job(store, "Fan-favourite class returns", "Force Gaming", 3.3, 1, "queued", 0, history=_history(1))

    # Three candidates from the scan.
    _add_job(store, "Console price goes up again", "The Act Man", 5.6, 0, "candidate", 0)
    _add_job(store, "Surprise demo drops tonight", "Darth Microtransaction", 2.4, 0, "candidate", 0)
    _add_job(store, "Day-one patch is 60 GB", "Luke Stephens", 4.7, 0, "candidate", 0)
