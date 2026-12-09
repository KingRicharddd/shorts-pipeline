"""Pictures that pop up over a Short (popups.py): which, when, whose photo, how they are drawn and laid on."""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from engine import assemble, popups, sfx
from engine.errors import ApiError
from engine.openrouter import ModelError

from .test_final import FinalStages, clip
from .test_master import HAVE_FFMPEG

SCRIPT = "Stephen Gillett is Twitch's next CEO. Dan Clancy announced on December 2nd that he is stepping down. Gillett donated nearly $165,000 to political groups."
RESEARCH = {"found": [
    {"text": "a", "source_title": "Twitch names a new CEO - Dexerto", "source_url": "https://www.dexerto.com/twitch/new-ceo/"},
    {"text": "b", "source_title": "Twitch names a new CEO - Dexerto", "source_url": "https://www.dexerto.com/twitch/new-ceo/"},
    {"text": "c", "source_title": "The new CEO's donations | PC Gamer", "source_url": "https://www.pcgamer.com/donations/"},
    {"text": "d", "source_title": "No address", "source_url": "http://plain.example/x"}]}


def words_of(text: str, each: float = 0.4) -> list[dict]:
    return [{"text": w, "start": round(i * each, 2), "end": round((i + 1) * each, 2)} for i, w in enumerate(text.split())]


def plan(people=(), articles=()) -> str:
    return json.dumps({"people": list(people), "articles": list(articles)})


def wiki(*pages: dict) -> bytes:
    return json.dumps({"query": {"pages": {str(i): dict(p, index=i) for i, p in enumerate(pages, 1)}}}).encode()


def page(title: str, src: str = "https://thumb.wikimedia.org/wikipedia/commons/thumb/e/ea/X.jpg/960px-X.jpg", width: int = 900, about: str = "American business executive") -> dict:
    return {"title": title, "description": about, "extract": f"{title} is an executive.", "thumbnail": {"source": src, "width": width, "height": 1100}, "pageimage": "X.jpg"}


class WhichPictures(unittest.TestCase):
    def test_the_articles_are_the_sources_of_the_facts_once_each(self):
        self.assertEqual(popups.sources_of(RESEARCH), [{"url": "https://www.dexerto.com/twitch/new-ceo/", "title": "Twitch names a new CEO - Dexerto"},
                                                       {"url": "https://www.pcgamer.com/donations/", "title": "The new CEO's donations | PC Gamer"}])
        for nothing in (None, {}, {"found": "x"}, []):
            self.assertEqual(popups.sources_of(nothing), [])

    def test_only_what_the_script_really_says_is_kept(self):
        got = popups.read("```json\n" + plan(
            [{"name": "Stephen Gillett", "who": "incoming Twitch CEO", "said": "Stephen Gillett is Twitch's"}, {"name": "Twitch", "who": "a company", "said": "Twitch's next CEO"},
             {"name": "Phil Spencer", "who": "Xbox", "said": "Phil Spencer said"}, {"name": "stephen gillett", "who": "again", "said": "Gillett donated"}, "junk"],
            [{"source": 2, "said": "Gillett donated nearly $165,000"}, {"source": 9, "said": "Dan Clancy announced"}, {"source": 2, "said": "Dan Clancy announced"}, {"source": True, "said": "Dan Clancy"}]) + "\n```", SCRIPT, 2)
        self.assertEqual([(p["name"], p["said"]) for p in got["people"]], [("Stephen Gillett", "Stephen Gillett is Twitch's")])
        self.assertEqual(got["articles"], [{"kind": "article", "source": 2, "said": "Gillett donated nearly $165,000"}])
        self.assertEqual(popups.read(plan(), SCRIPT, 2), {"people": [], "articles": []})
        for bad in ("no", "[1]"):
            with self.assertRaises(ValueError):
                popups.read(bad, SCRIPT, 2)

    def test_an_unreadable_plan_is_asked_for_once_more(self):
        replies = iter(["sorry", plan([{"name": "Dan Clancy", "who": "outgoing CEO", "said": "Dan Clancy announced"}])])
        asked = []

        def chat(body):
            asked.append(body)
            return {"text": next(replies), "cost": 0.001}
        got, cost = popups.ask(SCRIPT, popups.sources_of(RESEARCH), "m", chat)
        self.assertEqual((len(asked), len(got["people"]), cost), (2, 1, 0.002))
        self.assertIn("1. Twitch names a new CEO - Dexerto (www.dexerto.com)", asked[0]["messages"][1]["content"])
        with self.assertRaises(ValueError):
            popups.ask(SCRIPT, [], "m", lambda body: {"text": "sorry", "cost": 0})


class When(unittest.TestCase):
    W = words_of(SCRIPT)   # 24 words, 0.4 s each: "Dan" starts at 2.4 s, "Gillett donated" at 6.8 s

    def test_a_picture_comes_in_with_its_words_and_stays_a_little_after(self):
        got = popups.place([{"kind": "person", "name": "Dan Clancy", "said": "Dan Clancy announced"}], self.W, 30.0)
        self.assertEqual([(g["start"], g["end"]) for g in got], [(2.25, 5.8)], "0.15 s before its words, AFTER_WORDS past them")
        self.assertEqual(popups.find_words("Gillett donated nearly one hundred", self.W), (17, 19), "a number written another way still finds its place")
        self.assertIsNone(popups.find_words("never said", self.W))

    def test_pictures_never_overlap_run_past_the_end_or_sit_on_a_played_clip(self):
        items = [{"kind": "person", "name": "A", "said": "Stephen Gillett is"}, {"kind": "person", "name": "B", "said": "Dan Clancy announced"}, {"kind": "article", "source": 1, "said": "Gillett donated nearly"}]
        got = popups.place(items, self.W, 30.0)
        self.assertEqual([g["said"] for g in got], ["Stephen Gillett is", "Dan Clancy announced", "Gillett donated nearly"])
        for a, b in zip(got, got[1:]):
            self.assertGreaterEqual(b["start"], a["end"] + popups.GAP - 0.001)
            self.assertGreaterEqual(b["end"] - b["start"], popups.MIN_SHOW)
        self.assertEqual([g["said"] for g in popups.place(items, self.W, 6.0)], ["Stephen Gillett is"], "too little of the Short is left for the others")
        late = popups.place([items[0], {"kind": "person", "name": "B", "said": "Gillett is Twitch's"}], self.W, 30.0)
        self.assertEqual([g["said"] for g in late], ["Stephen Gillett is"], "one that would come in long after its words is dropped")
        clash = popups.place([{"kind": "article", "source": 1, "said": "Dan Clancy announced on"}, {"kind": "person", "name": "B", "said": "Clancy announced on December"}], self.W, 30.0)
        self.assertEqual([g["kind"] for g in clash], ["person"], "where both want the same moment, the person has it")
        later = popups.place([items[0], {"kind": "person", "name": "Stephen Gillett", "said": "Gillett is Twitch's"}], self.W, 30.0)
        self.assertEqual([(g["said"], g["start"]) for g in later], [("Stephen Gillett is", 0.0), ("Gillett is Twitch's", 6.65)], "no room at the first mention: the next time the name is said")
        self.assertEqual([g["said"] for g in popups.place(items, self.W, 30.0, blocked=[(0.0, 2.0)])], ["Dan Clancy announced", "Gillett donated nearly"])


class WhosePhoto(unittest.TestCase):
    def test_only_the_persons_own_page_with_a_free_photo_counts(self):
        got = popups.wiki_pages("Phil Spencer", lambda url, *a: wiki(
            page("Phil Spencer (business executive)"), page("Xbox (division)"), page("Phil Spencer (television personality)", src="https://upload.wikimedia.org/wikipedia/en/1/1a/P.jpg"),
            page("Phil Spencer (footballer)", width=90), {"title": "Phil Spencer (no picture)"}))
        self.assertEqual([p["title"] for p in got], ["Phil Spencer (business executive)"])

        def down(url, *a):
            raise popups.PopupError("Could not read en.wikipedia.org.")
        self.assertIsNone(popups.wiki_pages("Phil Spencer", down, wait=0), "not read is not the same as no such page")
        once = iter([None])

        def flaky(url, *a):
            if next(once, 1) is None:
                raise popups.PopupError("Could not read en.wikipedia.org.")
            return wiki(page("Phil Spencer"))
        self.assertEqual([p["title"] for p in popups.wiki_pages("Phil Spencer", flaky, wait=0)], ["Phil Spencer"], "asked once more")

    def test_a_model_must_agree_it_is_the_same_person(self):
        people = [{"name": "A B", "who": "x", "pages": [{"title": "A B", "about": "", "text": ""}]}, {"name": "C D", "who": "y", "pages": []},
                  {"name": "E F", "who": "z", "pages": [{"title": "E F (singer)", "about": "", "text": ""}, {"title": "E F (executive)", "about": "", "text": ""}]}]
        got, cost = popups.confirm(people, "m", lambda body: {"text": '{"pages": [1, 2]}', "cost": 0.001})
        self.assertEqual(([g and g["title"] for g in got], cost), (["A B", None, "E F (executive)"], 0.001))
        for reply in ('{"pages": [0, 0]}', '{"pages": [1]}', "sorry", '{"pages": [5, true]}'):
            self.assertEqual(popups.confirm(people, "m", lambda body: {"text": reply, "cost": 0})[0], [None, None, None], reply)

        def fails(body):
            raise ModelError("down")
        self.assertEqual(popups.confirm(people, "m", fails), ([None, None, None], 0.0))

    def test_the_photographer_and_licence_are_read_for_the_credit(self):
        meta = {"query": {"pages": {"1": {"imageinfo": [{"extmetadata": {"Artist": {"value": '<a href="x">Gage Skidmore</a>'}, "LicenseShortName": {"value": "CC BY-SA 3.0"}}}]}}}}
        self.assertEqual(popups.photo_credit("X.jpg", lambda url, *a: json.dumps(meta).encode()), "Gage Skidmore, CC BY-SA 3.0, Wikimedia Commons")
        self.assertEqual(popups.photo_credit("", lambda url, *a: b"{}"), "")
        shown = {"items": [{"kind": "person", "name": "Dan Clancy", "credit": "Gage Skidmore, CC BY-SA 3.0, Wikimedia Commons"}, {"kind": "person", "name": "A", "credit": "B", "on": False},
                           {"kind": "person", "name": "C", "credit": ""}, {"kind": "article", "name": "A headline", "credit": "Dexerto"}]}
        self.assertEqual(popups.credit_lines(shown), ["Photo of Dan Clancy: Gage Skidmore, CC BY-SA 3.0, Wikimedia Commons."])
        self.assertEqual(popups.credit_lines(None), [])
        self.assertEqual(popups.photo_credit("X.jpg", lambda url, *a: b"not json"), "")


class TheArticleCard(unittest.TestCase):
    def test_the_card_gets_the_sites_name_the_headline_and_the_lead_picture(self):
        html = b'<meta property="og:site_name" content="PC Gamer"><meta content="https://cdn.example/lead.jpg" property="og:image"><meta property="og:title" content="Other">'
        got = popups.article({"url": "https://www.pcgamer.com/donations/", "title": "The new CEO&#39;s donations | PC Gamer"}, lambda url, *a: html)
        self.assertEqual(got, {"site": "PC Gamer", "headline": "The new CEO&#39;s donations", "picture": "https://cdn.example/lead.jpg"})

        def down(url, *a):
            raise popups.PopupError("no")
        self.assertEqual(popups.article({"url": "https://blog.twitch.tv/en/x/", "title": "A New Chapter at Twitch"}, down), {"site": "twitch.tv", "headline": "A New Chapter at Twitch", "picture": ""})

    def test_a_long_headline_is_wrapped_and_cut_with_an_ellipsis(self):
        self.assertEqual(popups.wrap("one two three four five six seven", 9, 3), ["one two", "three", "four five"[:8].rstrip() + "…"])
        self.assertEqual(popups.wrap("short", 20, 3), ["short"])


class OnTheVideo(unittest.TestCase):
    def test_each_picture_fades_in_and_out_over_the_one_before(self):
        items = [{"file": "a.png", "start": 1.0, "end": 4.0}, {"file": "b.png", "start": 6.0, "end": 9.5}]
        self.assertEqual(popups.inputs(items, 60), ["-loop", "1", "-framerate", "60", "-t", "3.100", "-i", "a.png", "-loop", "1", "-framerate", "60", "-t", "3.600", "-i", "b.png"])
        g = popups.graph(items, 5, "vjoin", "vpop")
        self.assertEqual(len(g), 4)
        self.assertTrue(g[0].startswith("[5:v]format=rgba,fade=t=in:st=0:d=0.500:alpha=1,fade=t=out:st=2.500:d=0.500:alpha=1,setpts=PTS+1.000/TB[pop0]"))
        self.assertTrue(g[1].startswith("[vjoin][pop0]overlay=") and g[1].endswith("enable='between(t,1.000,4.000)'[vpop0]"))
        self.assertTrue(g[3].startswith("[vpop0][pop1]overlay=") and g[3].endswith("[vpop]"))


@unittest.skipUnless(HAVE_FFMPEG and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
class Drawn(unittest.TestCase):
    def test_cards_are_drawn_and_a_short_is_rendered_with_one_over_it(self):
        from .test_blip import write_wav
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            photo = d / "photo.jpg"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=gray:s=400x500:d=1", "-frames:v", "1", str(photo)], check=True)
            fonts = sfx.assets("fonts")
            a = popups.card(d / "pop" / "article.png", d / "work", fonts, "Dexerto", "Twitch's new CEO is a big gamer: 100% sure, he says", photo)
            b = popups.card(d / "pop" / "plain.png", d / "work", fonts, "twitch.tv", "A New Chapter at Twitch")
            c = popups.cut_card(d / "pop" / "person.png", d / "work", fonts, photo, "Dan Clancy", "outgoing Twitch CEO")
            sizes = [tuple(int(x) for x in subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height,pix_fmt", "-of", "csv=p=0", str(f)],
                                                          capture_output=True, text=True).stdout.strip().split(",")[:2]) for f in (a, b, c)]
            self.assertEqual([s[0] for s in sizes], [880, 880, 880])
            self.assertGreater(sizes[0][1], sizes[1][1] + 400, "the lead picture sits on top of the words")
            video = clip(d / "a.mp4")
            write_wav(d / "voice.wav", [(5.0, 0.2)], rate=48000)
            shots = [{"start": 0.0, "end": 5.0, "file": str(video), "at": 0.5, "credit": None, "missing": False}]
            r = assemble.render(shots, d / "voice.wav", [{"start": 0.0, "end": 5.0}], ["one two three"], d / "out" / "short.mp4", nvenc=False,
                                popups=[{"file": str(a), "start": 0.5, "end": 3.5}, {"file": str(d / "gone.png"), "start": 1.0, "end": 2.0}, {"file": str(b), "start": 4.0, "end": 9.0}])
            self.assertEqual((r["popups"], r["width"], r["height"]), (1, 1080, 1920), "a picture whose file has gone, or that runs past the end, is left out")
            self.assertAlmostEqual(r["seconds"], 5.0, delta=0.3)


@unittest.skipUnless(HAVE_FFMPEG and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
class ThroughAssemble(FinalStages):
    def tools(self, reply: str, pages: bytes = b"") -> popups.Tools:
        photo = Path(self.tmp.name) / "p.jpg"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=400x500:d=1", "-q:v", "2", "-frames:v", "1", str(photo)], check=True)
        self.fetched: list[str] = []

        def get(url, *a):
            self.fetched.append(url)
            if "en.wikipedia.org/w/api.php" in url:
                return pages
            if "commons.wikimedia.org" in url:
                return b"{}"
            return photo.read_bytes()

        def chat(body):
            system = body["messages"][0]["content"]
            return {"text": '{"pages": [1]}' if system == popups.CONFIRM else reply, "cost": 0.001}
        return popups.Tools(get=get, chat=chat, cutout=lambda src, dest: 0.0)

    def test_a_named_person_gets_a_picture_which_can_be_hidden_and_none_is_planned_twice(self):
        e = self.eng
        e.popup_tools = self.tools(plan([{"name": "Hook Line", "who": "a test person", "said": "Hook line"}]), wiki(page("Hook Line")))
        jid = self.at_review()
        d = e.job_detail(jid)
        self.assertEqual([(p["kind"], p["name"], p["on"], p["url"], p["cutout"]) for p in d["popups"]["items"]], [("person", "Hook Line", True, "https://en.wikipedia.org/wiki/Hook_Line", False)])
        self.assertEqual(d["popups"]["items"][0]["start"], 0.0)
        self.assertTrue((Path(e.data_dir) / "video" / f"job{jid}" / "popups" / "popup1.png").is_file())
        self.assertFalse((Path(e.data_dir) / "video" / f"job{jid}" / "popups" / "work").exists())
        lines = self.lines(e, jid)
        self.assertIn("1 pop-up picture placed: Hook Line at 0 s", lines)
        self.assertIsNone(e.plan_popups(jid), "planned once: a render never asks again")
        hidden = e.set_popup(jid, {"index": 0, "on": False})
        self.assertFalse(hidden["popups"]["items"][0]["on"])
        self.assertIn("Pop-up picture hidden: Hook Line", self.lines(e, jid))
        for body, status in (({"index": 4, "on": True}, 404), ({"index": "0", "on": True}, 400), ({"on": True}, 400), ([], 400)):
            with self.assertRaises(ApiError) as c:
                e.set_popup(jid, body)
            self.assertEqual(c.exception.status, status, body)

    def test_trouble_with_the_pictures_never_stops_the_short_and_off_means_off(self):
        e = self.eng

        def broken(body):
            raise ModelError("OpenRouter is not answering.")
        e.popup_tools = popups.Tools(get=lambda url, *a: b"", chat=broken)
        jid = self.at_review()
        d = e.job_detail(jid)
        self.assertEqual((d["popups"]["items"], d["popups"]["notes"]), ([], ["The pictures could not be planned: OpenRouter is not answering."]))
        self.assertIn("No pop-up pictures for this Short (The pictures could not be planned: OpenRouter is not answering.)", self.lines(e, jid))
        e.set_popups(False)
        self.assertFalse(e.state()["popups"])
        self.assertIsNone(e.plan_popups(jid, again=True))
        with self.assertRaises(ApiError):
            e.set_popups("yes")


if __name__ == "__main__":
    unittest.main()
