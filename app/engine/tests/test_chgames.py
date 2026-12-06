"""The games a creator covers: the list kept per channel, the scan that fills it, and what the routine check leaves out.

Nothing here touches the network or a model: the engine is given a fake scanner and a fake game scanner.
"""
from __future__ import annotations

import unittest

from engine import chgames, scan
from engine.errors import ApiError
from engine.openrouter import ModelError
from engine.scan import ChannelCheck, Short

from .helpers import wait_until
from .test_scan import RECENT, ScanCase

POE, D4 = "Path of Exile 2", "Diablo IV"


class TheRecord(unittest.TestCase):
    def test_a_channel_nobody_opened_takes_everything(self):
        rec = chgames.read(None)
        self.assertTrue(rec["all"])
        self.assertTrue(all(chgames.allowed(rec, g) for g in (POE, "", None)))

    def test_a_first_scan_lists_the_games_switched_on(self):
        rec = chgames.read("not json")
        added = chgames.merge(rec, {"a": POE, "b": D4, "c": "", "d": "path of exile 2"}, when="2026-12-04 18:00", cost=0.0004)
        self.assertEqual(added, [POE, D4])
        self.assertEqual(rec["list"], [{"title": POE, "on": True, "new": False}, {"title": D4, "on": True, "new": False}])
        self.assertEqual(rec["videos"], {"a": POE, "b": D4, "c": "", "d": POE}, "one spelling per game")
        self.assertEqual((rec["scanned"], rec["cost"]), ("2026-12-04 18:00", 0.0004))
        self.assertNotIn("videos", chgames.public(rec))

    def test_with_all_off_only_the_ticked_games_pass_and_a_later_game_arrives_off_and_marked_new(self):
        rec = chgames.read(None)
        chgames.merge(rec, {"a": POE, "b": D4})
        chgames.choose(rec, {"all": False, "other": False, "games": {D4: False}})
        self.assertTrue(chgames.allowed(rec, POE))
        self.assertFalse(chgames.allowed(rec, D4))
        self.assertFalse(chgames.allowed(rec, ""), "Shorts about no one game follow the Other switch")
        self.assertTrue(chgames.allowed(rec, None), "a Short nobody could place is let through")
        self.assertEqual(chgames.merge(rec, {"c": "Hades II"}), ["Hades II"])
        self.assertEqual(rec["list"][-1], {"title": "Hades II", "on": False, "new": True})
        self.assertFalse(chgames.allowed(rec, "Hades II"))
        chgames.choose(rec, {"games": {"Hades II": True}})
        self.assertEqual(rec["list"][-1], {"title": "Hades II", "on": True, "new": False})
        chgames.choose(rec, {"all": True})
        self.assertTrue(all(g["on"] for g in rec["list"]), "All switches every game on")
        self.assertEqual(chgames.read(chgames.write(rec)), rec)

    def test_a_bad_choice_is_refused_in_plain_words(self):
        rec = chgames.read(None)
        for body in ([], {"all": "yes"}, {"games": {"Nope": True}}, {"games": {POE: 1}}):
            with self.assertRaises(ValueError):
                chgames.choose(rec, body)

    def test_the_reply_is_read_for_the_ids_asked_about_only(self):
        self.assertEqual(chgames.parse('```json\n{"a": "Path of  Exile 2", "b": "", "z": "X", "c": 4}\n```', ["a", "b", "c"]), {"a": POE, "b": ""})
        with self.assertRaises(ModelError):
            chgames.parse("no idea", ["a"])

    def test_the_feed_gives_each_short_the_start_of_its_description(self):
        feed = b"""<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns:media="http://search.yahoo.com/mrss/" xmlns="http://www.w3.org/2005/Atom">
 <entry><yt:videoId>abcDEF12345</yt:videoId><title>This armour is immortal</title><published>2026-11-30T18:41:06+00:00</published>
  <media:group><media:description>Skin of the Loyal.
#PathofExile2 #PoE2</media:description><media:community><media:statistics views="9"/></media:community></media:group></entry></feed>"""
        self.assertEqual(scan.parse_feed(feed)[1][0].about, "Skin of the Loyal. #PathofExile2 #PoE2")


def feed(ch):
    """Six ordinary Shorts and three over-performers: one on each game and one about none."""
    views = [100] * 6 + [900, 800, 700]
    return [Short(f"v{i}", f"Short {i}", v, RECENT) for i, v in enumerate(views)]


GAMES = {"v6": POE, "v7": D4, "v8": ""}


class InTheEngine(ScanCase):
    def chan(self, e):
        return next(c for c in e.state()["channels"] if c["handle"] == "@Moxsy")

    def test_a_scan_of_a_creators_games_fills_the_list_and_a_failed_one_says_why(self):
        e = self.start(lambda ch: ChannelCheck(ch["channel_id"], None, []))
        cid = self.chan(e)["id"]
        self.assertEqual(self.chan(e)["games"], {"all": True, "other": True, "scanned": None, "list": [], "busy": False, "problem": ""})
        e.game_scanner = lambda ch: ({"a": POE, "b": D4, "c": ""}, 0.0003)
        e.scan_channel_games(cid)
        wait_until(lambda: self.chan(e)["games"]["scanned"], msg="games scanned")
        g = self.chan(e)["games"]
        self.assertEqual([x["title"] for x in g["list"]], [POE, D4])
        self.assertFalse(g["busy"])

        def broken(ch):
            raise ModelError("OpenRouter has no credit left.")
        e.game_scanner = broken
        e.scan_channel_games(cid)
        wait_until(lambda: self.chan(e)["games"]["problem"], msg="problem shown")
        self.assertEqual(self.chan(e)["games"]["problem"], "OpenRouter has no credit left.")
        self.assertEqual(len(self.chan(e)["games"]["list"]), 2, "a failed scan loses nothing")
        with self.assertRaises(ApiError):
            e.scan_channel_games(99999)
        with self.assertRaises(ApiError):
            e.set_channel_games(cid, {"games": {"Nope": True}})

    def test_the_check_offers_only_shorts_about_the_games_switched_on(self):
        asked = []

        def scanner(ch):
            found = ChannelCheck(ch["channel_id"], None, feed(ch))
            rec = chgames.read(ch.get("games"))
            if chgames.filtering(rec):   # what the real scanner does, with a stand-in for the model
                asked.append([s.video_id for s in found.shorts if s.video_id in GAMES and s.video_id not in rec["videos"]])
                found.games = {v: GAMES[v] for v in asked[-1]}
            return found

        e = self.start(scanner)
        cid = self.chan(e)["id"]
        e.game_scanner = lambda ch: ({"old1": POE, "old2": D4}, 0.0)
        e.scan_channel_games(cid)
        wait_until(lambda: self.chan(e)["games"]["scanned"], msg="games scanned")
        e.set_channel_games(cid, {"all": False, "other": False, "games": {D4: False}})
        e.set_running(True)
        wait_until(lambda: asked, msg="channel checked")
        wait_until(lambda: len(self.candidates(e)) == 1, msg="one candidate")
        self.assertEqual(self.candidates(e)[0]["url"], "https://www.youtube.com/shorts/v6")
        e.scan_now()
        wait_until(lambda: len(asked) >= 2, msg="second check")
        self.assertEqual(asked[1], [], "no Short is asked about twice")
        self.assertEqual(len(self.candidates(e)), 1, "what was left out stays out")

    def test_a_channel_left_on_all_is_never_asked_about_and_offers_everything(self):
        e = self.start(lambda ch: ChannelCheck(ch["channel_id"], None, feed(ch)))
        e.set_running(True)
        wait_until(lambda: len(self.candidates(e)) == 3, msg="three candidates")
