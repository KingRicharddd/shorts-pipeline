"""HTTP contract: auth, CORS, errors, validation, the 409/404 rules, SSE, and a real-process run."""
from __future__ import annotations

import engine
import http.client
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from engine import house
import urllib.request
from pathlib import Path

from engine.samples import REWRITES

from .helpers import TOKEN, Harness, SSEClient, quiet, wait_until

APP_DIR = Path(__file__).resolve().parents[2]  # app\ : the working directory `python -m engine` expects


class AuthAndCors(Harness):
    def test_token_rules(self):
        s, body, _ = self.call("GET", "/api/health", token=None)
        self.assertEqual(s, 401)
        self.assertIsInstance(body["error"], str)
        self.assertEqual(self.call("GET", "/api/state", token="nope")[0], 401)
        self.assertEqual(self.call("GET", "/api/state", token="")[0], 401)
        self.assertEqual(self.call("POST", "/api/run", {"running": True}, token="nope")[0], 401)
        self.assertEqual(self.call("GET", "/api/nothing", token=None)[0], 401)  # auth is checked before routing
        s, body, _ = self.call("GET", "/api/health")
        self.assertEqual((s, body), (200, {"ok": True, "version": engine.__version__, "dev": True}))
        self.assertEqual(self.call("GET", f"/api/health?token={TOKEN}", token=None)[0], 200)  # query form
        self.assertEqual(self.call("GET", "/api/health?token=wrong", token=None)[0], 401)

    def test_cors_on_every_response_and_preflight_needs_no_token(self):
        for call in (
            self.call("GET", "/api/state"),
            self.call("GET", "/api/state", token="bad"),
            self.call("GET", "/api/jobs/999"),
            self.call("GET", "/api/missing"),
            self.call("OPTIONS", "/api/jobs/1/action", token=None, headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST"}),
        ):
            h = {k.lower(): v for k, v in call[2].items()}
            self.assertEqual(h["access-control-allow-origin"], "*")
            self.assertEqual(h["access-control-allow-headers"], "X-Token, Content-Type")
            self.assertEqual(h["access-control-allow-methods"], "GET, POST, DELETE, OPTIONS")
        self.assertEqual(self.call("OPTIONS", "/api/state", token=None)[0], 204)

    def test_errors_are_json_never_a_trace(self):
        for method, path, body in (("GET", "/api/nothing", None), ("PUT", "/api/state", None), ("POST", "/api/state", {}), ("GET", "/api/jobs/abc", None)):
            s, data, _ = self.call(method, path, body)
            self.assertGreaterEqual(s, 400)
            self.assertEqual(list(data), ["error"])
            self.assertNotIn("Traceback", data["error"])
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", "/api/run", body="{not json", headers={"X-Token": TOKEN, "Content-Type": "application/json"})
        r = conn.getresponse()
        self.assertEqual(r.status, 400)
        self.assertIn("error", json.loads(r.read()))
        conn.close()

    def test_the_source_short_has_a_player_page_and_only_a_job_found_on_youtube_has_one(self):
        found = self.eng.create_job(title="found", channel="x", multiple=3.0, video_id="abcDEF_-123", published="2026-11-30T12:15:10+00:00")
        own = self.eng.create_job(title="own topic", channel="x", multiple=3.0)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", f"/api/jobs/{found}/source?token={TOKEN}")
        r = conn.getresponse()
        page = r.read().decode("utf-8")
        conn.close()
        self.assertEqual((r.status, r.getheader("Content-Type")), (200, "text/html; charset=utf-8"))
        self.assertIn('src="https://www.youtube-nocookie.com/embed/abcDEF_-123?', page)
        self.assertNotIn(TOKEN, page)
        self.assertEqual(r.getheader("Referrer-Policy"), "strict-origin-when-cross-origin", "YouTube is told where the page is served, never the token")
        self.assertIn("frame-src https://www.youtube-nocookie.com", r.getheader("Content-Security-Policy"))
        self.assertEqual(self.call("GET", f"/api/jobs/{own}/source")[0], 404)
        tt = self.eng.create_job(title="from tiktok", channel="@someone", multiple=0.0, video_id="tt7700000000000000001")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", f"/api/jobs/{tt}/source?token={TOKEN}")
        r = conn.getresponse()
        page = r.read().decode("utf-8")
        conn.close()
        self.assertIn('src="https://www.tiktok.com/player/v1/7700000000000000001"', page, "a TikTok source plays in TikTok's own player")
        self.assertIn("frame-src https://www.tiktok.com", r.getheader("Content-Security-Policy"))
        self.assertEqual(self.call("GET", f"/api/jobs/{found}/source", token=None)[0], 401)
        on_board = {j["id"]: j for j in self.call("GET", "/api/state")[1]["jobs"]}
        self.assertEqual((on_board[found]["published"], on_board[own]["published"]), ("2026-11-30T12:15:10+00:00", None), "the card says when the source was posted")

    def test_auth_off_when_token_is_empty(self):
        from engine.api import make_server
        srv = make_server(self.eng, 0, "")
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            conn.request("GET", "/api/state")
            self.assertEqual(conn.getresponse().status, 200)
        finally:
            srv.shutdown()
            srv.server_close()


class Endpoints(Harness):
    def setUp(self):
        super().setUp()
        quiet(self.eng)

    def test_state_shape_matches_the_interface_types(self):
        s, st, _ = self.call("GET", "/api/state")
        self.assertEqual(s, 200)
        self.assertEqual(set(st), {"version", "brand", "seq", "dev", "sample", "running", "parallel", "models", "model_choices", "stages", "channels", "jobs", "today", "credits", "spend", "beat_pause", "folders", "research", "alerts", "approve_scripts", "popups", "voice", "own", "closed"})
        self.assertEqual(st["own"], {"percent": None, "auto_percent": 40, "games": []})
        self.assertEqual(st["research"], {"busy": False, "topic": "", "text": "", "ok": None, "cost": 0.0, "spent": 0.0, "recent": []})
        self.assertEqual([x["key"] for x in st["stages"]], ["scan", "breakdown", "script", "voice", "master", "shots", "footage", "assemble", "review"])
        self.assertEqual([x["lane"] for x in st["stages"]], ["none", "net", "net", "net", "cpu", "net", "net", "gpu", "none"])
        self.assertEqual([x["gate"] for x in st["stages"]], [False, False, False, False, False, False, False, False, True], "Script stops only while approve_scripts is on")
        self.assertEqual(set(st["stages"][0]), {"id", "key", "name", "hint", "gate", "lane"})
        self.assertEqual(set(st["channels"][0]), {"id", "name", "handle", "channel_id", "subs", "role", "enabled", "scanning", "games"})
        self.assertEqual([c["handle"] for c in st["channels"]][:3], ["@LukeStephensTV", "@LegendaryDrops", "@JorRaptor"])
        self.assertEqual(st["channels"][-1]["role"], "footage")
        self.assertEqual(st["today"], {"finished": 0, "goal": 3})
        self.assertEqual(set(st["folders"]), {"library", "finished", "reports", "sounds", "music", "own"})
        self.assertEqual((st["folders"]["sounds"], st["folders"]["music"]), ("", ""), "the editor's own folders are unset until chosen")
        self.assertEqual(set(st["model_choices"]), set(st["models"]))
        for stage, choices in st["model_choices"].items():
            self.assertEqual([c["id"] for c in choices if c["recommended"]], [st["models"][stage]], "exactly one recommended, and it is the default")
            self.assertEqual(set(choices[0]), {"id", "name", "note", "recommended"})
        self.assertTrue(all(c["id"].startswith("google/") for c in st["model_choices"]["breakdown"]))
        s2, body, _ = self.call("POST", "/api/settings", {"models": {"breakdown": "anthropic/claude-haiku-5.5"}})
        self.assertEqual(s2, 400, "breakdown refuses a model that cannot watch video")
        self.assertTrue(st["sample"] and st["dev"] and st["running"] is False)
        self.assertEqual(st["spend"], {"today": 0.0, "cap": 25.0})
        wait_until(lambda: self.call("GET", "/api/state")[1]["credits"] == 100.0, msg="balance from the voice service")

    def test_run_settings_scan(self):
        self.assertTrue(self.call("POST", "/api/run", {"running": True})[1]["running"])
        self.assertFalse(self.call("POST", "/api/run", {"running": False})[1]["running"])
        self.assertEqual(self.call("POST", "/api/run", {"running": "yes"})[0], 400)
        self.assertEqual(self.call("POST", "/api/run", {})[0], 400)
        for bad in (0, 5, -1, "2", 2.5, None, True):
            self.assertEqual(self.call("POST", "/api/settings", {"parallel": bad})[0], 400, bad)
        for good in (1, 4, 3):
            self.assertEqual(self.call("POST", "/api/settings", {"parallel": good})[1]["parallel"], good)
        s, st, _ = self.call("POST", "/api/scan")
        self.assertEqual(s, 200)
        self.assertFalse(st["running"], "Scan now checks the channels; it is not the Start switch")

    def test_add_channel_normalises_and_rejects(self):
        def add(handle, role="script"):
            return self.call("POST", "/api/channels", {"handle": handle, "role": role})

        s, st, _ = add("@NewChan")
        self.assertEqual(s, 200)
        c = st["channels"][-1]
        self.assertEqual((c["handle"], c["name"], c["subs"], c["channel_id"], c["enabled"], c["role"]), ("@NewChan", "@NewChan", None, None, True, "script"))
        self.assertEqual(add("Plain")[1]["channels"][-1]["handle"], "@Plain")
        self.assertEqual(add("https://www.youtube.com/@LinkChan", "footage")[1]["channels"][-1]["handle"], "@LinkChan")
        self.assertEqual(add("youtube.com/@Other/videos?x=1")[1]["channels"][-1]["handle"], "@Other")
        for dup in ("@newchan", "NEWCHAN", "https://youtube.com/@NewChan", "@IGN"):
            s, body, _ = add(dup)
            self.assertEqual(s, 400, dup)
            self.assertIn("already", body["error"])
        for blank in ("", "   ", "@", None, 5):
            self.assertEqual(add(blank)[0], 400, blank)
        self.assertEqual(add("a b")[0], 400)
        self.assertEqual(add("https://youtube.com/channel/UCabc")[0], 400)
        self.assertEqual(add("@Fine", "other")[0], 400)

    def test_toggle_and_delete_channel(self):
        st = self.call("GET", "/api/state")[1]
        cid = st["channels"][2]["id"]
        self.assertFalse(self.call("POST", f"/api/channels/{cid}", {"enabled": False})[1]["channels"][2]["enabled"])
        self.assertTrue(self.call("POST", f"/api/channels/{cid}", {"enabled": True})[1]["channels"][2]["enabled"])
        self.assertEqual(self.call("POST", f"/api/channels/{cid}", {"enabled": "x"})[0], 400)
        s, st, _ = self.call("DELETE", f"/api/channels/{cid}")
        self.assertEqual(s, 200)
        self.assertNotIn(cid, [c["id"] for c in st["channels"]])
        self.assertEqual(self.call("DELETE", f"/api/channels/{cid}")[0], 404)
        self.assertEqual(self.call("POST", "/api/channels/9999", {"enabled": True})[0], 404)

    def test_unknown_ids_are_404(self):
        self.assertEqual(self.call("GET", "/api/jobs/9999")[0], 404)
        self.assertEqual(self.call("POST", "/api/jobs/9999/action", {"action": "pick"})[0], 404)
        self.assertEqual(self.call("POST", "/api/jobs/9999/script", {"text": "x"})[0], 404)

    def test_actions_that_do_not_apply_are_409_with_a_plain_sentence(self):
        e = self.eng
        cand = e.create_job(title="cand", channel="x", multiple=3.0)
        queued = e.create_job(title="queued", channel="x", multiple=3.0, stage=1, status="queued")
        stuck = e.create_job(title="stuck", channel="x", multiple=3.0, stage=6, status="stuck", note="boom")
        gate = e.create_job(title="gate", channel="x", multiple=3.0, stage=2, status="waiting", progress=100, script="Hi.")
        review = e.create_job(title="review", channel="x", multiple=3.0, stage=8, status="waiting", progress=100)

        def act(jid, action, chunk=None):
            body = {"action": action} if chunk is None else {"action": action, "chunk": chunk}
            return self.call("POST", f"/api/jobs/{jid}/action", body)

        cases = [
            (cand, "approve"), (cand, "retry"), (cand, "rewrite"), (cand, "regen_chunk", 0),
            (queued, "pick"), (queued, "approve"), (queued, "retry"), (queued, "rewrite"), (queued, "regen_chunk", 0),
            (stuck, "pick"), (stuck, "approve"), (stuck, "rewrite"), (stuck, "regen_chunk", 0),
            (gate, "pick"), (gate, "retry"), (gate, "regen_chunk", 0),
            (review, "pick"), (review, "retry"), (review, "rewrite"),
        ]
        for c in cases:
            s, body, _ = act(*c)
            self.assertEqual(s, 409, c)
            self.assertTrue(body["error"].endswith(".") and len(body["error"].split()) >= 3, body)
        self.assertEqual(act(gate, "dance")[0], 400)
        # nothing moved
        st = self.call("GET", "/api/state")[1]
        by = {j["id"]: j for j in st["jobs"]}
        self.assertEqual((by[cand]["status"], by[queued]["status"], by[stuck]["status"], by[gate]["status"], by[review]["status"]),
                         ("candidate", "queued", "stuck", "waiting", "waiting"))

    def test_pick_skip_remove_retry_approve_over_http(self):
        e = self.eng
        a = e.create_job(title="a", channel="x", multiple=3.0)
        b = e.create_job(title="b", channel="x", multiple=3.0)
        s, st, _ = self.call("POST", f"/api/jobs/{a}/action", {"action": "pick"})
        self.assertEqual(s, 200)
        ja = next(j for j in st["jobs"] if j["id"] == a)
        self.assertEqual((ja["stage"], ja["status"], ja["progress"]), (1, "queued", 0))
        s, st, _ = self.call("POST", f"/api/jobs/{b}/action", {"action": "skip"})
        self.assertNotIn(b, [j["id"] for j in st["jobs"]])
        self.assertEqual(self.call("GET", f"/api/jobs/{b}")[0], 404)
        s, st, _ = self.call("POST", f"/api/jobs/{a}/action", {"action": "remove"})
        self.assertEqual(st["jobs"], [])
        stuck = e.create_job(title="s", channel="x", multiple=3.0, stage=6, status="stuck", note="why", progress=55)
        s, st, _ = self.call("POST", f"/api/jobs/{stuck}/action", {"action": "retry"})
        js = st["jobs"][0]
        self.assertEqual((js["status"], js["stage"], js["note"], js["progress"]), ("queued", 6, "", 0))

    def test_regen_chunk_validation(self):
        e = self.eng
        j = e.create_job(title="v", channel="x", multiple=3.0, stage=3, status="queued", script="One.\n\nTwo.")
        s, body, _ = self.call("POST", f"/api/jobs/{j}/action", {"action": "regen_chunk", "chunk": 0})
        self.assertEqual(s, 409)  # voice has not produced chunks yet
        e.store.replace_chunks(j, ["One.", "Two."])
        self.assertEqual(self.call("POST", f"/api/jobs/{j}/action", {"action": "regen_chunk", "chunk": 0})[0], 409)  # pending, not ready
        e.store.update_chunk(j, 0, status="ready", progress=100, take=1)
        self.assertEqual(self.call("POST", f"/api/jobs/{j}/action", {"action": "regen_chunk"})[0], 400)
        self.assertEqual(self.call("POST", f"/api/jobs/{j}/action", {"action": "regen_chunk", "chunk": 7})[0], 404)
        self.assertEqual(self.call("POST", f"/api/jobs/{j}/action", {"action": "regen_chunk", "chunk": 0})[0], 200)
        wait_until(lambda: self.call("GET", f"/api/jobs/{j}")[1]["chunks"][0]["take"] == 2, msg="regen over http")
        self.assertEqual(self.call("POST", f"/api/jobs/{j}/action", {"action": "regen_chunk", "chunk": 0})[0], 200)  # ready again, so allowed

    def test_saving_a_script_at_stage_2_does_not_move_the_job(self):
        j = self.eng.create_job(title="g", channel="x", multiple=3.0, stage=2, status="waiting", progress=100, script=REWRITES[0])
        before = self.call("GET", f"/api/jobs/{j}")[1]
        self.assertTrue(before["script"]["editable"])
        s, d, _ = self.call("POST", f"/api/jobs/{j}/script", {"text": "My own hook.\n\nAnd a beat."})
        self.assertEqual(s, 200)
        self.assertEqual(d["script"], {"text": "My own hook.\n\nAnd a beat.", "editable": True, "match": None, "mode": None, "seconds": None, "blocks": []})
        self.assertEqual((d["job"]["stage"], d["job"]["status"], d["job"]["progress"]), (2, "waiting", 100))
        again = self.call("GET", f"/api/jobs/{j}")[1]
        self.assertEqual(again["script"]["text"], "My own hook.\n\nAnd a beat.")
        self.assertEqual((again["job"]["stage"], again["job"]["status"]), (2, "waiting"))
        for i in range(3):  # autosave sends many; history should not fill with duplicates
            self.call("POST", f"/api/jobs/{j}/script", {"text": f"edit {i}"})
        self.assertEqual([h["text"] for h in self.call("GET", f"/api/jobs/{j}")[1]["history"]].count("Script edited"), 1)
        self.assertEqual(self.call("POST", f"/api/jobs/{j}/script", {"text": 5})[0], 400)

    def test_saving_a_script_outside_stage_2_is_409(self):
        for stage, status in ((0, "candidate"), (1, "queued"), (3, "queued"), (8, "waiting")):
            j = self.eng.create_job(title=f"s{stage}", channel="x", multiple=3.0, stage=stage, status=status, script="Keep me.")
            s, body, _ = self.call("POST", f"/api/jobs/{j}/script", {"text": "changed"})
            self.assertEqual(s, 409, stage)
            self.assertEqual(self.call("GET", f"/api/jobs/{j}")[1]["script"]["text"], "Keep me.")
            self.assertFalse(self.call("GET", f"/api/jobs/{j}")[1]["script"]["editable"])

    def test_job_detail_shape(self):
        j = self.eng.create_job(title="d", channel="x", multiple=3.0)
        d = self.call("GET", f"/api/jobs/{j}")[1]
        self.assertEqual(set(d), {"job", "source", "tics", "games", "publish", "popups", "cost", "credits", "voice", "video", "script", "chunks", "shots", "master", "history",
                                  "edit", "edit_state", "words", "cuts", "plate", "plate_old", "moved", "report", "research", "clips", "qc"})
        self.assertEqual(set(d["source"]), {"hook", "beats"})
        self.assertEqual(len(d["source"]["beats"]), 4)
        self.assertEqual((d["chunks"], d["shots"], d["master"], d["history"]), ([], [], None, []))
        # the editor's part is always there, also on a job that cannot be edited
        self.assertEqual(d["edit"], {"sounds": [], "zooms": [], "music": {"track": None, "gain_db": 0.0, "start": 0.0, "fade_in": 0.5, "fade_out": 1.5}, "whoosh_on_cuts": False, "transitions": [], "captions": []})
        self.assertEqual(d["edit_state"], {"can_edit": False, "changed": False, "rendering": False, "needs_render": False, "why": "This is a sample job. It has no real video to edit."})
        self.assertEqual((d["words"], d["cuts"], d["plate"]), ([], [], False))

    def test_the_editors_routes_need_the_token_and_a_job_that_is_there(self):
        for method, path in (("POST", "/api/jobs/1/edit"), ("GET", "/api/jobs/1/plate"), ("GET", "/api/jobs/1/shots/0/options"), ("POST", "/api/jobs/1/shots/0"),
                             ("GET", "/api/jobs/1/frame?src=0&at=1"), ("GET", "/api/sfx"), ("GET", "/api/sfx/file?id=x"), ("GET", "/api/music"), ("GET", "/api/music/file?id=x")):
            self.assertEqual(self.call(method, path, {} if method == "POST" else None, token=None)[0], 401, path)
            self.assertEqual(self.call(method, path, {} if method == "POST" else None, token="wrong")[0], 401, path)
        for method, path in (("POST", "/api/jobs/9999/edit"), ("GET", "/api/jobs/9999/plate"), ("GET", "/api/jobs/9999/shots/0/options"), ("POST", "/api/jobs/9999/shots/0"),
                             ("GET", "/api/jobs/9999/frame?src=0&at=1"), ("GET", "/api/sfx/file?id=x"), ("GET", "/api/music/file?id=x")):
            s, body, _ = self.call(method, path, {} if method == "POST" else None)
            self.assertEqual((s, list(body)), (404, ["error"]), path)
        self.assertEqual(self.call("GET", "/api/jobs/1/edit")[0], 405)
        self.assertEqual(self.call("POST", "/api/sfx", {})[0], 405)
        self.assertEqual(self.call("POST", "/api/jobs/9999/action", {"action": "rerender"})[0], 404)
        j = self.eng.create_job(title="cand", channel="x", multiple=3.0)
        s, body, _ = self.call("POST", f"/api/jobs/{j}/action", {"action": "rerender"})
        self.assertEqual((s, body["error"]), (409, "This is a sample job. It has no real video to render."))
        self.assertEqual(self.call("POST", f"/api/jobs/{j}/edit", {"sounds": "x"})[0], 409, "a job that cannot be edited is refused before its plan is even read")
        self.assertEqual(self.call("GET", f"/api/jobs/{j}/shots/0/options")[0], 404)
        self.assertEqual(self.call("GET", f"/api/jobs/{j}/frame?src=0&at=1")[0], 404)
        self.assertEqual(self.call("POST", "/api/settings", {"sounds_dir": "relative"})[0], 400)


class LiveFeed(Harness):
    def _open(self, path=None):
        c = SSEClient(self.port, path or f"/api/events?token={TOKEN}")
        self.addCleanup(c.close)
        return c

    def test_state_on_connect_and_on_change_and_bad_token_rejected(self):
        self.assertEqual(self.call("GET", "/api/events", token="bad")[0], 401)
        c = self._open()
        self.assertEqual(c.status, 200)
        self.assertIn("text/event-stream", c.headers["content-type"])
        self.assertEqual(c.headers["access-control-allow-origin"], "*")
        name, st = c.next()
        self.assertEqual(name, "state")
        self.assertEqual(st["parallel"], 2)
        first = st["seq"]
        self.assertIsInstance(first, int)
        reply = self.call("POST", "/api/settings", {"parallel": 4})[1]
        name, st = c.next()
        self.assertEqual((name, st["parallel"]), ("state", 4))
        self.assertGreater(reply["seq"], first, "every change gets a higher number, in replies and in the feed alike")
        self.assertGreaterEqual(st["seq"], reply["seq"], "so the page can drop an older answer that arrives after a newer one")
        self.assertEqual(self.call("GET", "/api/state")[1]["seq"], st["seq"], "reading changes nothing")

    def test_seq_never_goes_back_when_the_engine_is_restarted(self):
        before = self.call("POST", "/api/settings", {"parallel": 3})[1]["seq"]
        self.eng.stop()
        time.sleep(0.01)
        self.assertGreater(self.engine(start=False).state()["seq"], before)

    def test_events_are_coalesced_to_about_four_a_second(self):
        c = self._open()
        c.next()  # the immediate one

        def burst():
            for i in range(40):  # 40 changes over about 0.9 s, far faster than 4 a second
                self.call("POST", "/api/settings", {"parallel": 1 + i % 4})
                time.sleep(0.02)

        t0 = time.monotonic()
        threading.Thread(target=burst, daemon=True).start()
        got = []
        while time.monotonic() - t0 < 1.4:
            ev = c.next(timeout=0.3)
            if ev and ev[0] == "state":
                got.append(ev[1]["parallel"])
        elapsed = time.monotonic() - t0
        self.assertLessEqual(len(got), int(elapsed * 4) + 2, f"{len(got)} events in {elapsed:.2f}s")
        self.assertGreaterEqual(len(got), 3, "it should still keep up, just not per change")
        self.assertEqual(got[-1], 1 + 39 % 4, "the final state always arrives")

    def test_disconnect_leaves_no_thread_behind(self):
        def others():
            return len([t for t in threading.enumerate() if t is not threading.current_thread()])

        before = others()
        clients = [self._open() for _ in range(5)]
        for c in clients:
            c.next()
        wait_until(lambda: others() >= before + 5, msg="5 feed threads")
        for c in clients:
            c.close()
        wait_until(lambda: others() <= before, timeout=4, msg="feed threads to exit after the browsers hang up")

    def test_idle_feed_sends_a_ping_comment(self):
        import engine.api as api
        old = api.SSE_PING_EVERY
        api.SSE_PING_EVERY = 0.4  # the real value is 15 s; shortened so the test can see one
        try:
            c = self._open()
            c.next()
            ev = c.next(timeout=3.0)
            self.assertEqual(ev, ("comment", "ping"))
        finally:
            api.SSE_PING_EVERY = old

    def test_feed_ends_when_the_engine_stops(self):
        c = self._open()
        c.next()
        self.eng.stop()
        with self.assertRaises(EOFError):
            for _ in range(10):
                c.next(timeout=2.0)


class RealProcess(unittest.TestCase):
    """Starts `python -m engine` for real, the way the shell will."""

    def test_ready_state_events_shutdown(self):
        tmp = tempfile.mkdtemp(prefix="engine-proc-")
        data = os.path.join(tmp, "nested", "data")
        errlog = open(os.path.join(tmp, "stderr.txt"), "wb")
        # Point the voice tool at nothing, so the real process never calls Higgsfield from a test.
        env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1", SHORTS_PIPELINE_HIGGSFIELD=os.path.join(tmp, "no-such-tool.exe"))
        proc = subprocess.Popen(
            [sys.executable, "-m", "engine", "--port", "0", "--data", data, "--token", "tok", "--demo", "--dev"],
            cwd=str(APP_DIR), stdout=subprocess.PIPE, stderr=errlog, env=env,
        )
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        lines: "queue.Queue[str]" = queue.Queue()
        threading.Thread(target=lambda: [lines.put(l.decode().rstrip("\r\n")) for l in proc.stdout], daemon=True).start()  # type: ignore[union-attr]
        try:
            first = lines.get(timeout=15)
        except queue.Empty:
            self.fail("no READY line within 15 s")
        self.assertRegex(first, r"^READY \d+$")
        port = int(first.split()[1])
        base = f"http://127.0.0.1:{port}"

        def get(path, token="tok"):
            req = urllib.request.Request(base + path, headers={"X-Token": token})
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read())

        self.assertEqual(get("/api/health"), {"ok": True, "version": engine.__version__, "dev": True})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            get("/api/state", token="wrong")
        self.assertEqual(cm.exception.code, 401)
        st = get("/api/state")
        # a real engine process reads the real house.json, not the tests' stand-in owner: a copy made for someone else starts with none
        on_file = house._merged(json.loads(house.FILE.read_text(encoding="utf-8")))["channels"]
        self.assertEqual(len(st["channels"]), len(on_file))
        self.assertEqual(len(st["jobs"]), 8)
        self.assertFalse(st["running"])

        with urllib.request.urlopen(f"{base}/api/events?token=tok", timeout=10) as feed:
            name = None
            while True:
                line = feed.readline().decode().rstrip("\n")
                if line.startswith("event:"):
                    name = line[6:].strip()
                elif line.startswith("data:"):
                    break
            self.assertEqual(name, "state")
            self.assertEqual(json.loads(line[5:])["version"], engine.__version__)

        self.assertTrue(os.path.exists(os.path.join(data, "pipeline.db")))
        req = urllib.request.Request(base + "/api/shutdown", data=b"{}", method="POST", headers={"X-Token": "tok", "Content-Type": "application/json"})
        t0 = time.monotonic()
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual(json.loads(r.read()), {"ok": True})
        proc.wait(timeout=10)
        took = time.monotonic() - t0
        self.assertEqual(proc.returncode, 0)
        self.assertLess(took, 3.0, f"shutdown took {took:.2f}s")
        errlog.close()
        stderr = Path(tmp, "stderr.txt").read_text(errors="replace")
        self.assertNotIn("Traceback", stderr)
        self.assertEqual([p.name for p in Path(data).iterdir() if p.name not in ("house.json", "fonts")], ["pipeline.db"],
                             "only the db (and the kept house values of a copy that has any) is left in --data after a clean exit")
        print(f"\n[real process] READY line: {first!r}; shutdown took {took:.2f}s", file=sys.stderr)

    def test_missing_or_busy_port_exits_nonzero_without_ready(self):
        import socket
        tmp = tempfile.mkdtemp(prefix="engine-busy-")
        blocker = socket.socket()
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        try:
            port = blocker.getsockname()[1]
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
            r = subprocess.run([sys.executable, "-m", "engine", "--port", str(port), "--data", tmp, "--token", "t"],
                               cwd=str(APP_DIR), capture_output=True, timeout=20, env=env)
            self.assertNotEqual(r.returncode, 0)
            self.assertNotIn(b"READY", r.stdout)
        finally:
            blocker.close()


if __name__ == "__main__":
    unittest.main()
