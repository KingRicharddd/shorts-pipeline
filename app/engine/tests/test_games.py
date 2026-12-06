"""Which game is the main one, and what the others are named for (games.py), and what the shot plan does with it."""
import json
import unittest

from engine import games, openrouter, shots


def reply(**kw):
    return json.dumps(kw)


class Parse(unittest.TestCase):
    def test_a_comparison(self):
        g = games.parse(reply(main="Grand Theft Auto VI", format="comparison", others=[
            {"title": "Grand Theft Auto V", "role": "comparison", "point": "got a 60 fps mode on the same consoles"},
            {"title": "GTA 6", "role": "mention", "point": "the same game again"},
            {"title": "Red Dead Redemption 2", "role": "nonsense", "point": ""}]))
        self.assertEqual(g["main"], "Grand Theft Auto VI")
        self.assertEqual(g["format"], "comparison")
        self.assertEqual([o["title"] for o in g["others"]], ["Grand Theft Auto V"], "the main game again and an unknown role are dropped")

    def test_a_list_needs_two_games(self):
        g = games.parse(reply(main="", format="list", others=[{"title": "Halo 7", "role": "list", "point": "out on the 4th"}, {"title": "Fable", "role": "list", "point": "out on the 9th"}]))
        self.assertEqual((g["main"], g["format"]), ("", "list"))
        one = games.parse(reply(main="Halo 7", format="list", others=[{"title": "Fable", "role": "list", "point": "x"}]))
        self.assertEqual(one["format"], "single", "one listed game beside a main game is not a list")

    def test_rubbish_is_refused(self):
        for bad in ("not json", "[]", reply(main="", format="single", others=[])):
            with self.assertRaises(openrouter.ModelError, msg=bad):
                games.parse(bad)

    def test_line_and_role(self):
        g = {"main": "Grand Theft Auto VI", "format": "comparison", "others": [{"title": "Grand Theft Auto V", "role": "comparison", "point": "60 fps mode"}]}
        self.assertEqual(games.line(g), "Main game: Grand Theft Auto VI. Compared with: Grand Theft Auto V (60 fps mode).")
        self.assertEqual(games.role_of("GTA 6", g), "main")
        self.assertEqual(games.role_of("GTA V", g), "comparison")
        self.assertEqual(games.role_of("PlayStation 5", g), "")
        self.assertEqual((games.line(None), games.role_of("GTA 6", None)), ("", ""))


class InTheShotPlan(unittest.TestCase):
    CHUNKS = [{"start": 0.0, "end": 8.0}, {"start": 8.2, "end": 16.0}]
    TEXTS = ["one two three four five six seven eight", "nine ten eleven twelve thirteen fourteen fifteen sixteen"]

    def plan(self, subjects, g):
        def planner(title, cells, model):
            self.assertEqual(len(cells), len(subjects))
            return {"game": "Grand Theft Auto V", "cost": 0.0, "shots": [{"what": "a street", "kind": "gameplay", "subject": s, "type": "game", "search": ""} for s in subjects]}
        return shots.build("t", self.CHUNKS, self.TEXTS, 16.0, "m", planner, g)

    def test_roles_main_and_passing_mentions(self):
        g = {"main": "Grand Theft Auto VI", "format": "comparison", "others": [
            {"title": "Grand Theft Auto V", "role": "comparison", "point": "60 fps"}, {"title": "Bully", "role": "mention", "point": ""}]}
        p = self.plan(["GTA 6", "GTA 6", "Bully", "GTA 6", "Grand Theft Auto V", "Grand Theft Auto V", "GTA 6", "GTA 6"], g)
        self.assertEqual(p["game"], "GTA 6", "the record's main game wins over the planner's")
        self.assertEqual([s["role"] for s in p["shots"]], ["main", "main", "main", "main", "comparison", "comparison", "main", "main"])
        self.assertEqual(p["shots"][2]["subject"], "GTA 6", "a two-second mention stays on the main game")
        self.assertEqual(p["shots"][4]["subject"], "Grand Theft Auto V")

    def test_no_record_changes_nothing(self):
        p = self.plan(["GTA 6"] * 6 + ["Grand Theft Auto V"] * 2, None)
        self.assertEqual({s["role"] for s in p["shots"]}, {""})
        self.assertEqual(p["shots"][7]["subject"], "Grand Theft Auto V")


if __name__ == "__main__":
    unittest.main()
