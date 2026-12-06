"""The direct ElevenLabs voice: the requests it makes, what it does with the answers, and choosing it in Settings.

Nothing here reaches ElevenLabs or uses a real key: the service is pointed at a stand-in server on this PC.
"""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from engine import voice
from engine.errors import ApiError
from engine.scheduler import Engine
from engine.voice import VoiceError

AUDIO = b"ID3" + b"\x00" * 600


class Stand(BaseHTTPRequestHandler):
    """Answers as ElevenLabs does, and keeps what it was asked."""
    asked: list[dict] = []
    fail: tuple[int, dict] | None = None

    def log_message(self, *a):  # quiet
        pass

    def _answer(self, code: int, body: bytes, kind: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _do(self) -> None:
        n = int(self.headers.get("Content-Length") or 0)
        Stand.asked.append({"how": self.command, "path": self.path, "key": self.headers.get("xi-api-key"),
                            "body": json.loads(self.rfile.read(n)) if n else None})
        if Stand.fail:
            return self._answer(Stand.fail[0], json.dumps(Stand.fail[1]).encode(), "application/json")
        if self.path == "/v1/user/subscription":
            return self._answer(200, json.dumps({"character_count": 2500, "character_limit": 30000}).encode(), "application/json")
        if self.path == "/v1/voices":
            return self._answer(200, json.dumps({"voices": [{"voice_id": "abc123", "name": "Me"}]}).encode(), "application/json")
        self._answer(200, AUDIO, "audio/mpeg")

    do_GET = do_POST = _do


class Served(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Stand)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        Stand.asked, Stand.fail = [], None
        for p in (mock.patch.object(voice.ElevenLabs, "api", f"http://127.0.0.1:{self.server.server_address[1]}/v1"),
                  mock.patch.dict("os.environ", {voice.ELEVEN_KEY: "test-key"})):
            p.start()
            self.addCleanup(p.stop)


class Service(Served):
    def test_a_take_is_asked_for_in_the_chosen_voice_and_saved(self):
        s = voice.ElevenLabs("abc123", "eleven_multilingual_v2")
        text = "This game just slipped again."
        self.assertEqual(s.quote(text), round(len(text) / 1000, 3))
        self.assertEqual(Stand.asked, [], "the price is worked out here: no request, nothing spent")
        dest = self.tmp / "a" / "take.mp3"
        s.generate(text, dest)
        self.assertEqual(dest.read_bytes(), AUDIO)
        self.assertFalse(dest.with_suffix(".mp3.part").exists())
        (ask,) = Stand.asked
        self.assertEqual((ask["how"], ask["path"], ask["key"]), ("POST", "/v1/text-to-speech/abc123?output_format=mp3_44100_128", "test-key"))
        self.assertEqual(ask["body"], {"text": text, "model_id": "eleven_multilingual_v2",
                                       "voice_settings": {"stability": voice.STABILITY, "similarity_boost": voice.SIMILARITY}})

    def test_the_balance_is_the_characters_left_in_thousands(self):
        s = voice.ElevenLabs("abc123")
        self.assertEqual(s.balance(), 27.5)
        self.assertEqual(s.voices(), [("abc123", "Me")])
        self.assertEqual((s.label, s.unit, s.pace, getattr(s, "paid", True)), ("ElevenLabs · your cloned voice", "ElevenLabs characters (thousands)", "eleven", True))

    def test_a_whole_take_goes_through_the_same_limits_as_higgsfield(self):
        s = voice.ElevenLabs("abc123")
        reserved: list[float] = []
        got = voice.take(s, "one two three", self.tmp / "t.mp3", reserved.append, measure=lambda p: 1.2)
        self.assertEqual((got["credits"], reserved, got["note"]), (0.013, [0.013], ""))
        with self.assertRaises(VoiceError) as e:
            voice.take(s, "word " * 500, self.tmp / "u.mp3", reserved.append, measure=lambda p: 99.0)
        self.assertIn("ElevenLabs quoted 2.5 credits for one chunk", str(e.exception))
        self.assertEqual(len(reserved), 1, "nothing reserved or bought above the ceiling")

    def test_what_went_wrong_is_said_in_plain_words(self):
        s = voice.ElevenLabs("abc123")
        for code, body, said, retry in (
            (401, {"detail": {"status": "invalid_api_key", "message": "Invalid API key"}}, voice.BAD_ELEVEN_KEY, False),
            (401, {"detail": {"status": "quota_exceeded", "message": "This request exceeds your quota."}}, voice.NO_ELEVEN_QUOTA, False),
            (404, {"detail": {"status": "voice_not_found", "message": "no"}}, "ElevenLabs has no voice with that ID on this account. Check the voice ID in Settings.", False),
            (429, {"detail": {"status": "too_many_concurrent_requests", "message": "slow"}}, "ElevenLabs is busy or rate-limiting requests.", True),
            (500, {"detail": "boom"}, "ElevenLabs refused the request (500). boom", True),
        ):
            Stand.fail = (code, body)
            with self.assertRaises(VoiceError) as e:
                s.generate("hello there", self.tmp / "x.mp3")
            self.assertEqual((str(e.exception), e.exception.retry), (said, retry))
            self.assertNotIn("test-key", str(e.exception))
        self.assertFalse((self.tmp / "x.mp3").exists())

    def test_no_key_or_no_voice_stops_before_any_request(self):
        with self.assertRaises(VoiceError) as e:
            voice.ElevenLabs("").quote("hello")
        self.assertEqual((str(e.exception), e.exception.retry), (voice.NO_VOICE, False))
        with mock.patch.dict("os.environ", {voice.ELEVEN_KEY: ""}), mock.patch.object(voice.os, "name", "posix"):
            with self.assertRaises(VoiceError) as e:
                voice.ElevenLabs("abc123").generate("hello", self.tmp / "y.mp3")
        self.assertEqual((str(e.exception), e.exception.retry), (voice.NO_ELEVEN_KEY, False))
        self.assertEqual(Stand.asked, [])

    def test_higgsfield_without_a_voice_says_so(self):
        with self.assertRaises(VoiceError) as e:
            voice.Higgsfield("").quote("hello")
        self.assertEqual(str(e.exception), voice.NO_VOICE)
        self.assertEqual(voice.Higgsfield().label, "Higgsfield · Richard-V09 · Eleven v4 Turbo")
        self.assertEqual(voice.Higgsfield("another-voice").label, "Higgsfield · your cloned voice · Eleven v4 Turbo")


class Chosen(Served):
    def engine(self) -> Engine:
        e = Engine(tempfile.mkdtemp(dir=self.tmp), dev=True, scanner=lambda ch: None)
        self.addCleanup(e.stop)
        return e

    def test_elevenlabs_is_chosen_with_its_voice_id_and_kept(self):
        e = self.engine()
        e.set_voice("elevenlabs", elevenlabs_voice_id=" abc123 ")
        v = e.state()["voice"]
        self.assertEqual((v["id"], v["label"], v["local"], v["unit"]), ("elevenlabs", "ElevenLabs · your cloned voice", False, "ElevenLabs characters (thousands)"))
        self.assertEqual((v["elevenlabs_voice_id"], v["elevenlabs_model"], v["higgsfield_voice_id"]), ("abc123", "eleven_multilingual_v2", "test-higgsfield-voice"))
        self.assertIsInstance(e.voice_service, voice.ElevenLabs)
        self.assertEqual((e.voice_service.voice_id, e.voice_service.model), ("abc123", "eleven_multilingual_v2"))
        again = Engine(str(e.data_dir), dev=True, scanner=lambda ch: None)
        self.addCleanup(again.stop)
        self.assertEqual((again.voice, again.elevenlabs_voice), ("elevenlabs", "abc123"))
        self.assertIsInstance(again.voice_service, voice.ElevenLabs)

    def test_the_ids_can_be_changed_or_cleared_and_are_checked(self):
        e = self.engine()
        e.set_voice("higgsfield", higgsfield_voice_id="", elevenlabs_model="eleven_v3")
        self.assertEqual((e.voice_service.voice_id, e.state()["voice"]["elevenlabs_model"]), ("", "eleven_v3"))
        self.assertEqual(e.state()["voice"]["choices"][-2]["name"], "Your cloned voice on Eleven v4 Turbo, through Higgsfield (uses Higgsfield credits)")
        e.set_voice(elevenlabs_model="")
        self.assertEqual(e.elevenlabs_model, "eleven_multilingual_v2", "empty = the standard model")
        for bad in ("abc 123", "https://elevenlabs.io/voice/abc", "a" * 81, 7):
            with self.assertRaises(ApiError):
                e.set_voice(elevenlabs_voice_id=bad)
        with self.assertRaises(ApiError):
            e.set_voice("eleven")

    def test_the_only_cloned_voice_there_is_gets_picked(self):
        self.assertEqual(Engine._paid_default("", "abc123"), "elevenlabs")
        self.assertEqual(Engine._paid_default("hf", "abc123"), "higgsfield")
        self.assertEqual(Engine._paid_default("", ""), "higgsfield")


if __name__ == "__main__":
    unittest.main()
