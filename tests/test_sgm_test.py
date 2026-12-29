"""Points + threes SGM test, with made-up games and no network. Run: python -m unittest discover tests"""
import contextlib, io, json, os, random, sys, tempfile, unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import bet_log, picks, sgm_test as S, value_alerts as va

NOW = datetime.now(timezone.utc)
iso = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")


def games(n=30):
    rnd, out = random.Random(4), []
    for i in range(n):
        t = rnd.randint(0, 6)
        out.append([(NOW - timedelta(days=2 * i + 3)).date().isoformat(), "BOS", "vs", 35, 18 + 3 * t + rnd.randint(-6, 6), 8, 8, t, 0, 1, 3, "LAL"])
    return out


def event(start=5, book="sportsbet"):
    o = lambda side, pt, pr: {"name": side, "description": "Star Man", "point": pt, "price": pr}
    m = lambda k, *os_: {"key": k, "outcomes": list(os_)}
    return {"id": "E1", "sport_key": S.SPORT, "commence_time": iso(NOW + timedelta(hours=start)), "fetched": iso(NOW),
            "home_team": "Los Angeles Lakers", "away_team": "Boston Celtics",
            "sharp": {"markets": [m(S.PTS, o("Over", 27.5, 1.9), o("Under", 27.5, 1.9)), m(S.THREES, o("Over", 2.5, 1.9), o("Under", 2.5, 1.9))]},
            "bookmakers": [{"key": book, "markets": [m(S.PTS + "_alternate", o("Over", 24.5, 1.4), o("Over", 29.5, 2.2)),
                                                     m(S.THREES + "_alternate", o("Over", 1.5, 1.3), o("Over", 3.5, 2.8))]}]}


class Av:
    def __init__(self, *teams, status=""):
        self.confirmed, self.status = set(teams), status

    def check(self, name, team=None):
        return {"s": self.status}


def stats(gs=None):
    return {"teams": {"Los Angeles Lakers": "LAL", "Boston Celtics": "BOS"}, "by": {"Star Man": "star man"},
            "players": {"star man": {"n": "Star Man", "team": "LAL", "g": gs or games()}}}


class Maths(unittest.TestCase):
    def test_both(self):
        self.assertAlmostEqual(S.both(.75, .8, 0), .6, 6)
        self.assertAlmostEqual(S.both(.5, .5, .5), 1 / 3, 6)          # known exact answer
        self.assertAlmostEqual(S.both(.5, .5, -.5), 1 / 6, 6)
        self.assertLess(S.both(.75, .8, .3), S.both(.75, .8, .7))
        self.assertLessEqual(S.both(.75, .8, .95), .75)

    def test_need_is_never_under_the_margin(self):
        for f in (1.4, 1.54, 1.8, 2.013):
            self.assertGreaterEqual(S.need(f) + 1e-9, f * S.MARGIN)
        self.assertEqual(S.need(1.5), 1.65)

    def test_link(self):
        self.assertGreater(S.own_link(games()), .5)
        self.assertIsNone(S.own_link(games(5)))
        self.assertIsNone(S.own_link([[*g[:7], 2, *g[8:]] for g in games()]))   # same threes every night
        self.assertEqual(S.pool_link([]), S.LINK)


class Finding(unittest.TestCase):
    def find(self, ev, confirmed=("LAL",), st=None, status="", early=False):
        return S.find(ev, st or stats(), Av(*confirmed, status=status), S.LINK, NOW, early)

    def test_one_combo_per_player(self):
        out = self.find(event())
        self.assertEqual(len(out), 1)
        b = out[0]
        self.assertGreater(b["p"], b["cx"] * b["cy"])
        self.assertTrue(S.MIN_FAIR <= b["fair"] <= S.MAX_FAIR)

    def test_left_out(self):
        self.assertEqual(self.find(event(), confirmed=("BOS",)), [])
        self.assertEqual(len(self.find(event(), confirmed=(), early=True)), 1)
        self.assertEqual(self.find(event(), status="Questionable"), [])
        self.assertEqual(self.find(event(start=-1)), [])
        self.assertEqual(self.find(event(start=20)), [])
        self.assertEqual(self.find(event(book="pinnacle")), [])
        self.assertEqual(self.find(event(), st=stats(games(6))), [])
        stale = dict(event(), fetched=iso(NOW - timedelta(hours=2)))
        self.assertEqual(self.find(stale), [])
        self.assertEqual(self.find(dict(event(), sharp={})), [])   # no Pinnacle line


class Grading(unittest.TestCase):
    def grade(self, pts, threes, mins=35):
        t = NOW - timedelta(hours=5)
        b = {"start": iso(t), "desc": "Star Man", "x": 24.5, "y": 1.5, "result": None}
        S.grade(b, {"nba": stats([[t.date().isoformat(), "BOS", "vs", mins, pts, 5, 5, threes, 0, 0, 0, "LAL"]])}, NOW)
        return b["result"]

    def test_needs_both(self):
        self.assertEqual(self.grade(25, 2), "win")
        self.assertEqual(self.grade(40, 1), "loss")
        self.assertEqual(self.grade(24, 5), "loss")
        self.assertEqual(self.grade(0, 0, mins=0), "void")

    def test_verdict(self):
        mk = lambda w: [{"p": .6, "cx": .7, "cy": .7, "result": "win" if i < w else "loss"} for i in range(400)]
        self.assertIn("Passed", S.report(S.summary(mk(240)))[-1])
        self.assertIn("Didn't pass", S.report(S.summary(mk(190)))[-1])
        self.assertIn("Not enough", S.report(S.summary(mk(240)[:100]))[-1])


class WholeRun(unittest.TestCase):
    def run_main(self, list_on, teams=("LAL",)):
        d, pushes, key = tempfile.mkdtemp(), [], "k" * 32
        data = {"props": {"events": [event()]}, "stats": {"nba": stats()}}
        env = {"ODDS_ALERTS_KEY": key, "NTFY_TOPIC": "t", "SGM_LIST": list_on}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(S, "PATH", d + "/s.json"), \
                mock.patch.object(S, "LIST_HOURS", (0, 24)), mock.patch.object(S, "daily_list", lambda bets, now: [b["desc"] for b in bets]), \
                mock.patch.object(bet_log, "load_data", lambda: data), \
                mock.patch.object(va, "availability", lambda: Av(*teams)), \
                mock.patch.object(va, "_push", lambda *a, **k: pushes.append(a) or True), contextlib.redirect_stdout(out):
            S.main(); S.main()
        with open(d + "/s.json") as f:
            raw = f.read()
        return picks.decrypt_with_key(json.loads(raw), key), pushes, out.getvalue() + raw

    def test_silent_private_and_no_doubles(self):
        log, pushes, public = self.run_main("0")
        self.assertEqual(len(log["bets"]), 1)
        self.assertEqual(pushes, [])
        self.assertIn("1 points, 1 threes, 1 both, 1 with", public)
        self.assertNotIn("Star", public)   # Actions logs and the odds-data branch are public

    def test_morning_list_goes_once_and_does_not_wait_for_lineups(self):
        log, pushes, _ = self.run_main("1", teams=())
        self.assertEqual(log["bets"], [])   # ...but the test itself does
        self.assertEqual(len(pushes), 1)


if __name__ == "__main__":
    unittest.main()
