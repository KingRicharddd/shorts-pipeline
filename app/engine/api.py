"""HTTP + Server-Sent Events front for the engine. Standard library only, 127.0.0.1 only."""
from __future__ import annotations

import hmac
import json
import logging
import os
import re
import select
import socket
import sys
import threading
import time
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlsplit

from . import __version__, sfx, tiktok
from .errors import ApiError, EngineStopping
from .scheduler import Engine

log = logging.getLogger("engine.http")

SSE_MIN_GAP = 0.25     # at most ~4 state events per second
SSE_PING_EVERY = 15.0
MAX_BODY = 1_000_000
MAX_ID = 2 ** 63 - 1     # the largest id the database can hold; anything above cannot exist

CORS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "X-Token, Content-Type",
    "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
}


class EngineServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"  # on Windows SO_REUSEADDR would let a second copy steal the port
    request_queue_size = 32

    engine: Engine
    token: str

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError, socket.timeout)):
            return  # a client went away mid-response; not worth a traceback
        log.error("unhandled error serving %s: %s", client_address, "".join(traceback.format_exception_only(type(exc), exc)).strip())

    def request_stop(self) -> None:
        """Stop the engine, then the listener. Run from a helper thread."""
        time.sleep(0.05)  # let the shutdown reply leave the socket
        self.engine.stop()
        self.shutdown()


def make_server(engine: Engine, port: int, token: str, host: str = "127.0.0.1") -> EngineServer:
    srv = EngineServer((host, port), ApiHandler)
    srv.engine = engine
    srv.token = token or ""
    return srv


SOURCE_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Source Short</title>
<style>html,body{margin:0;height:100%%;background:#000;overflow:hidden}iframe{position:absolute;inset:0;width:100%%;height:100%%;border:0}</style></head>
<body><iframe src="https://www.youtube-nocookie.com/embed/%s?rel=0&amp;playsinline=1" title="The source Short on YouTube" referrerpolicy="strict-origin-when-cross-origin"
 allow="autoplay; encrypted-media; picture-in-picture; fullscreen" allowfullscreen></iframe></body></html>
"""

# The same for a job whose source is a TikTok: TikTok's own player.
TIKTOK_PAGE = SOURCE_PAGE.replace("https://www.youtube-nocookie.com/embed/%s?rel=0&amp;playsinline=1", "%s").replace("on YouTube", "on TikTok")


def hide_token(text: str) -> str:
    """Media links and the live feed carry the token in their address; it must never reach the log."""
    return re.sub(r"token=[^&\s\"]*", "token=<hidden>", text)


Route = tuple[str, "re.Pattern[str]", str]
ROUTES: list[Route] = [
    ("GET", re.compile(r"/api/health"), "r_health"),
    ("GET", re.compile(r"/api/state"), "r_state"),
    ("GET", re.compile(r"/api/events"), "r_events"),
    ("POST", re.compile(r"/api/run"), "r_run"),
    ("POST", re.compile(r"/api/settings"), "r_settings"),
    ("POST", re.compile(r"/api/scan"), "r_scan"),
    ("POST", re.compile(r"/api/topics"), "r_topics"),
    ("POST", re.compile(r"/api/own"), "r_own_add"),
    ("POST", re.compile(r"/api/links"), "r_link_add"),
    ("POST", re.compile(r"/api/ideas"), "r_idea_add"),
    ("POST", re.compile(r"/api/channels"), "r_channel_add"),
    ("POST", re.compile(r"/api/channels/(\d+)"), "r_channel_set"),
    ("DELETE", re.compile(r"/api/channels/(\d+)"), "r_channel_delete"),
    ("POST", re.compile(r"/api/channels/(\d+)/games"), "r_channel_games"),
    ("POST", re.compile(r"/api/channels/(\d+)/games/scan"), "r_channel_games_scan"),
    ("GET", re.compile(r"/api/jobs/(\d+)"), "r_job"),
    ("POST", re.compile(r"/api/jobs/(\d+)/action"), "r_job_action"),
    ("POST", re.compile(r"/api/jobs/(\d+)/script"), "r_job_script"),
    ("GET", re.compile(r"/api/jobs/(\d+)/chunks/(\d+)/audio"), "r_chunk_audio"),
    ("POST", re.compile(r"/api/jobs/(\d+)/chunks/(\d+)/voice"), "r_chunk_voice"),
    ("POST", re.compile(r"/api/jobs/(\d+)/chunks/(\d+)/take"), "r_chunk_take"),
    ("POST", re.compile(r"/api/jobs/(\d+)/shots/(\d+)/trim"), "r_shot_trim"),
    ("POST", re.compile(r"/api/jobs/(\d+)/shots/(\d+)/split"), "r_shot_split"),
    ("GET", re.compile(r"/api/jobs/(\d+)/master/audio"), "r_master_audio"),
    ("GET", re.compile(r"/api/jobs/(\d+)/video"), "r_job_video"),
    ("GET", re.compile(r"/api/jobs/(\d+)/source"), "r_job_source"),
    ("POST", re.compile(r"/api/jobs/(\d+)/edit"), "r_job_edit"),
    ("POST", re.compile(r"/api/jobs/(\d+)/popups"), "r_job_popups"),
    ("GET", re.compile(r"/api/jobs/(\d+)/plate"), "r_job_plate"),
    ("GET", re.compile(r"/api/jobs/(\d+)/cover/(\d+)"), "r_job_cover"),
    ("POST", re.compile(r"/api/jobs/(\d+)/cover/(\d+)"), "r_job_cover_words"),
    ("GET", re.compile(r"/api/jobs/(\d+)/shots/(\d+)/options"), "r_shot_options"),
    ("POST", re.compile(r"/api/jobs/(\d+)/shots/(\d+)/own"), "r_shot_own"),
    ("GET", re.compile(r"/api/jobs/(\d+)/own"), "r_job_own"),
    ("POST", re.compile(r"/api/jobs/(\d+)/shots/(\d+)"), "r_shot_move"),
    ("GET", re.compile(r"/api/jobs/(\d+)/frame"), "r_job_frame"),
    ("GET", re.compile(r"/api/sfx"), "r_sfx"),
    ("GET", re.compile(r"/api/sfx/file"), "r_sfx_file"),
    ("GET", re.compile(r"/api/music"), "r_music"),
    ("GET", re.compile(r"/api/music/file"), "r_music_file"),
    ("POST", re.compile(r"/api/shutdown"), "r_shutdown"),
]


class ApiHandler(BaseHTTPRequestHandler):
    server: EngineServer  # type: ignore[assignment]
    server_version = "ShortsEngine/" + __version__
    protocol_version = "HTTP/1.0"  # one request per connection; keeps shutdown and SSE simple
    timeout = 30

    # -- plumbing ---------------------------------------------------------------------------------
    @property
    def engine(self) -> Engine:
        return self.server.engine

    def log_message(self, format: str, *args: Any) -> None:
        log.info("%s %s", self.address_string(), hide_token(format % args))

    def send_error(self, code: int, message: Optional[str] = None, explain: Optional[str] = None) -> None:  # JSON, never HTML
        try:
            phrase = HTTPStatus(code).phrase
        except ValueError:
            phrase = "Error"
        self._send_json(code, {"error": (message or phrase).rstrip(".") + "."})

    def _cors(self) -> None:
        for k, v in CORS.items():
            self.send_header(k, v)

    def _send_json(self, status: int, obj: Any) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "The request has a bad Content-Length.")
        if length > MAX_BODY:
            raise ApiError(413, "The request body is too large.")
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "The request body must be valid JSON.")
        if not isinstance(data, dict):
            raise ApiError(400, "The request body must be a JSON object.")
        return data

    def _check_token(self, query: dict[str, list[str]]) -> None:
        want = self.server.token
        if not want:
            return  # auth is off for browser development
        given = self.headers.get("X-Token") or (query.get("token") or [""])[0]
        if not given or not hmac.compare_digest(given.encode("utf-8"), want.encode("utf-8")):
            raise ApiError(401, "Missing or wrong token.")

    # -- dispatch ---------------------------------------------------------------------------------
    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def do_DELETE(self) -> None:
        self._handle("DELETE")

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def _handle(self, method: str) -> None:
        parts = urlsplit(self.path)
        query = parse_qs(parts.query)
        self.query = query  # for the few routes that take more than ids (a frame's time, a sound's id)
        try:
            self._check_token(query)
            path = parts.path.rstrip("/") or "/"
            other_method = False
            for m, rx, name in ROUTES:
                hit = rx.fullmatch(path)
                if not hit:
                    continue
                if m != method:
                    other_method = True
                    continue
                ids = [int(g) for g in hit.groups()]
                if any(i > MAX_ID for i in ids):
                    raise ApiError(404, "Not found.")  # SQLite cannot even look such a number up
                getattr(self, name)(*ids)
                return
            if other_method:
                raise ApiError(405, "That method is not allowed here.")
            raise ApiError(404, "Not found.")
        except ApiError as e:
            self._send_json(e.status, {"error": e.message})
        except EngineStopping:
            self._send_json(503, {"error": "The engine is shutting down."})
        except (ConnectionError, TimeoutError, socket.timeout):
            raise
        except Exception:
            log.exception("error handling %s %s", method, hide_token(self.path))
            self._send_json(500, {"error": "Something went wrong inside the engine. Details are in its log."})

    def _state(self) -> None:
        self._send_json(200, self.engine.state())

    # -- routes -----------------------------------------------------------------------------------
    def r_health(self) -> None:
        self._send_json(200, {"ok": True, "version": __version__, "dev": self.engine.dev})

    def r_state(self) -> None:
        self._state()

    def r_run(self) -> None:
        body = self._read_json()
        if not isinstance(body.get("running"), bool):
            raise ApiError(400, "running must be true or false.")
        self.engine.set_running(body["running"])
        self._state()

    def r_settings(self) -> None:
        body = self._read_json()
        folders = ("library_dir", "finished_dir", "sounds_dir", "music_dir", "reports_dir", "own_dir")
        voices = ("voice", "clones_dir", "qwen_python", "whisper_python", "higgsfield_voice_id", "elevenlabs_voice_id", "elevenlabs_model")
        if not {"parallel", "models", "credit_cap", "beat_pause", "approve_scripts", "popups", "own_percent", *folders, *voices} & set(body):
            raise ApiError(400, "Send parallel, models, credit_cap, beat_pause, approve_scripts, library_dir, finished_dir, sounds_dir, music_dir, reports_dir, "
                                "voice, clones_dir, qwen_python, whisper_python, higgsfield_voice_id, elevenlabs_voice_id, elevenlabs_model, own_dir or own_percent.")
        if set(voices) & set(body):
            self.engine.set_voice(*(body.get(k) for k in voices))
        if set(folders) & set(body):
            self.engine.set_folders(*(body.get(k) for k in folders))
        if "own_percent" in body:
            self.engine.set_own_percent(body["own_percent"])
        if "approve_scripts" in body:
            self.engine.set_approve_scripts(body["approve_scripts"])
        if "popups" in body:
            self.engine.set_popups(body["popups"])
        if "beat_pause" in body:
            self.engine.set_beat_pause(body["beat_pause"])
        if "credit_cap" in body:
            self.engine.set_credit_cap(body["credit_cap"])
        if "parallel" in body:
            self.engine.set_parallel(body["parallel"])
        if "models" in body:
            self.engine.set_models(body["models"])
        self._state()

    def r_scan(self) -> None:
        self._read_json()
        self.engine.scan_now()
        self._state()

    def r_topics(self) -> None:
        self.engine.research_topic(self._read_json().get("topic"))
        self._state()

    def r_own_add(self) -> None:
        body = self._read_json()
        self.engine.add_own(body.get("url"), body.get("text"))
        self._state()

    def r_link_add(self) -> None:
        self.engine.add_link(self._read_json().get("url"))
        self._state()

    def r_idea_add(self) -> None:
        self.engine.add_idea(self._read_json().get("text"))
        self._state()

    def r_channel_add(self) -> None:
        body = self._read_json()
        self.engine.add_channel(body.get("handle"), body.get("role"))
        self._state()

    def r_channel_set(self, channel_id: int) -> None:
        self.engine.set_channel_enabled(channel_id, self._read_json().get("enabled"))
        self._state()

    def r_channel_delete(self, channel_id: int) -> None:
        self.engine.remove_channel(channel_id)
        self._state()

    def r_channel_games(self, channel_id: int) -> None:
        self.engine.set_channel_games(channel_id, self._read_json())
        self._state()

    def r_channel_games_scan(self, channel_id: int) -> None:
        self.engine.scan_channel_games(channel_id)
        self._state()

    def r_job(self, job_id: int) -> None:
        self._send_json(200, self.engine.job_detail(job_id))

    def r_job_action(self, job_id: int) -> None:
        body = self._read_json()
        self.engine.job_action(job_id, body.get("action"), body.get("chunk"), body.get("own"), body.get("brief"), body.get("direction"))
        self._state()

    def r_job_script(self, job_id: int) -> None:
        self._send_json(200, self.engine.save_script(job_id, self._read_json().get("text")))

    def r_master_audio(self, job_id: int) -> None:
        self._send_audio(self.engine.master_audio(job_id))

    def r_chunk_voice(self, job_id: int, idx: int) -> None:
        self._send_json(200, self.engine.revoice_chunk(job_id, idx, self._read_json().get("text")))

    def r_chunk_take(self, job_id: int, idx: int) -> None:
        self._send_json(200, self.engine.use_take(job_id, idx, self._read_json().get("take")))

    def r_shot_trim(self, job_id: int, shot: int) -> None:
        self._send_json(200, self.engine.trim_shot(job_id, shot, self._read_json().get("t")))

    def r_shot_split(self, job_id: int, shot: int) -> None:
        self._send_json(200, self.engine.split_shot(job_id, shot, self._read_json().get("t")))

    def r_chunk_audio(self, job_id: int, idx: int) -> None:
        self._send_audio(self.engine.chunk_audio(job_id, idx, self._arg("take")))

    def r_job_cover(self, job_id: int, n: int) -> None:
        self._send_audio(self.engine.job_cover(job_id, n))

    def r_job_cover_words(self, job_id: int, n: int) -> None:
        body = self._read_json()
        self._send_json(200, self.engine.set_cover_words(job_id, n, body.get("lines"), body.get("punch"), body.get("style")))

    def r_job_video(self, job_id: int) -> None:
        self._send_audio(self.engine.job_video(job_id))

    def r_job_source(self, job_id: int) -> None:
        """A bare page holding YouTube's own player for the job's source Short. The app shows it in a frame: YouTube
        refuses to play for a page opened from a file (the installed app), and plays for one served from here. Only
        this address's origin is handed to YouTube as the referrer, never the token in it."""
        vid = self.engine.source_video(job_id)
        on_tiktok = tiktok.is_id(vid)
        body = (TIKTOK_PAGE % tiktok.player(vid) if on_tiktok else SOURCE_PAGE % vid).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-src " + ("https://www.tiktok.com" if on_tiktok else "https://www.youtube-nocookie.com"))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _arg(self, name: str) -> Optional[str]:
        """One value from the address after the question mark, or None when it is not there."""
        got = self.query.get(name)
        return got[0] if got else None

    def r_job_popups(self, job_id: int) -> None:
        self._send_json(200, self.engine.set_popup(job_id, self._read_json()))

    def r_job_edit(self, job_id: int) -> None:
        self._send_json(200, self.engine.save_edit(job_id, self._read_json()))

    def r_job_plate(self, job_id: int) -> None:
        self._send_audio(self.engine.job_plate(job_id))

    def r_shot_options(self, job_id: int, shot: int) -> None:
        self._send_json(200, self.engine.shot_options(job_id, shot))

    def r_shot_own(self, job_id: int, shot: int) -> None:
        self._read_json()
        self._send_json(200, self.engine.own_shot(job_id, shot))

    def r_job_own(self, job_id: int) -> None:
        self._send_json(200, self.engine.own_info(job_id))

    def r_shot_move(self, job_id: int, shot: int) -> None:
        body = self._read_json()
        # `focus_x` slides the shot's picture across its footage; sent alone, the shot stays where it is.
        self._send_json(200, self.engine.move_shot(job_id, shot, body.get("src"), body.get("at"), {"focus_x": body["focus_x"]} if "focus_x" in body else None))

    def r_job_frame(self, job_id: int) -> None:
        self._send_audio(self.engine.source_frame(job_id, self._arg("src"), self._arg("at"), self._arg("fx")))

    def r_sfx(self) -> None:
        self._send_json(200, self.engine.sounds_list())

    def r_sfx_file(self) -> None:
        self._send_audio(self.engine.sound_file(self._arg("id")))

    def r_music(self) -> None:
        self._send_json(200, self.engine.music_list())

    def r_music_file(self) -> None:
        self._send_audio(self.engine.music_file(self._arg("id")))

    def _send_audio(self, path: Any) -> None:
        """Send a media file. Honours a byte range, which a video player needs in order to seek."""
        size = path.stat().st_size
        start, end = 0, size - 1
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", (self.headers.get("Range") or "").strip())
        partial = bool(m and (m.group(1) or m.group(2)))
        if partial:
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            if start > end or start >= size:
                raise ApiError(416, "That part of the file does not exist.")
        with open(path, "rb") as f:
            f.seek(start)
            body = f.read(end - start + 1)
        kind = {**sfx.MEDIA_TYPES, ".mp4": "video/mp4", ".jpg": "image/jpeg"}.get(path.suffix.lower(), "audio/mpeg")
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", kind)
        self.send_header("Accept-Ranges", "bytes")
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def r_shutdown(self) -> None:
        self._send_json(200, {"ok": True})
        self.wfile.flush()
        threading.Thread(target=self.server.request_stop, name="shutdown", daemon=True).start()

    # -- live feed --------------------------------------------------------------------------------
    def _peer_closed(self) -> bool:
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            if readable:
                return self.connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return True
        return False

    def r_events(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self._cors()
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        eng = self.engine
        sent_version = -1
        last_send = 0.0
        last_write = time.monotonic()
        try:
            while not eng.stopping:
                with eng.cond:
                    eng.cond.wait_for(lambda: eng.version != sent_version or eng.stopping, timeout=1.0)
                    changed = eng.version != sent_version
                if eng.stopping:
                    break
                if changed:
                    gap = SSE_MIN_GAP - (time.monotonic() - last_send)
                    if gap > 0:  # coalesce: whatever changes during the gap rides in the next event
                        if eng._stop_evt.wait(gap):
                            break
                    version, state = eng.state_and_version()
                    data = json.dumps(state, ensure_ascii=False).encode("utf-8")
                    self.wfile.write(b"event: state\ndata: " + data + b"\n\n")
                    self.wfile.flush()
                    sent_version = version
                    last_send = last_write = time.monotonic()
                elif time.monotonic() - last_write >= SSE_PING_EVERY:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_write = time.monotonic()
                if self._peer_closed():
                    break
        except (ConnectionError, TimeoutError, socket.timeout, OSError):
            pass  # the browser went away; the thread simply ends
        except EngineStopping:
            pass
