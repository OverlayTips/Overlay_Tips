"""NFL projection + teammate hold (nfl_model.py, teammates.look_nfl), run through the real engine. Made-up players, no network."""
import os, sys, tempfile, unittest
from datetime import date, datetime, timedelta, timezone

os.environ.setdefault("OUT", tempfile.mkdtemp())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import hot, nfl_model as nm, teammates as tm, value_alerts as va, writeup

NFL = "americanfootball_nfl"
DAY = lambda i: (date.today() - timedelta(days=7 * i + 6)).isoformat()   # i = games ago
iso = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
START = iso(datetime.now(timezone.utc) + timedelta(hours=4))
GAME = "Buffalo Bills @ New York Jets"


def log(games=range(10), team="BUF", patt=0, car=0, tgt=0, rec=0, ryds=0):
    v = lambda x, i: x(i) if callable(x) else x
    return [[DAY(i), f"T{i}", "vs", 1, 0, 0, 0, v(patt, i), 0, v(car, i) * 4, v(car, i), v(rec, i), v(ryds, i), v(tgt, i), team] for i in games]


def stats(**extra):
    ps = {"star wideout": ("Star Wideout", "WR", log(tgt=8, rec=lambda i: 6 + i % 2, ryds=lambda i: 60 + 10 * (i % 4))),
          "main qb": ("Main Qb", "QB", log(patt=34)), "other wideout": ("Other Wideout", "WR", log(range(4, 10), tgt=9, rec=6, ryds=70)),
          "lead back": ("Lead Back", "RB", log(car=16, tgt=2, rec=1, ryds=8)), "bit part": ("Bit Part", "WR", log(tgt=2, rec=1, ryds=9))}
    ps.update(extra)
    pl = {k: {"n": n, "id": i, "team": g[0][-1], "pos": pos, "g": g} for i, (k, (n, pos, g)) in enumerate(ps.items())}
    return {"players": pl, "by": {v["n"]: k for k, v in pl.items()}, "teams": {"Buffalo Bills": "BUF", "New York Jets": "NYJ"}}


def look(outs=(), ques=(), who="Star Wideout", mk="player_receptions", pt=5.5, side="Over", st=None):
    return tm.look_nfl(who, side, pt, mk, GAME, st or stats(), outs, ques)


def why(m, hours=4):
    start = iso(datetime.now(timezone.utc) + timedelta(hours=hours))
    return va.mates_rule({"src_item": {"mates": m}, "start": start, "price": 1.9, "edge": 6, "log": {"sport_key": NFL, "desc": "x", "side": "Over"}})


class Teammates(unittest.TestCase):
    def test_who_counts(self):
        names = lambda **k: [x["n"] for x in look(ques=["Main Qb", "Other Wideout", "Lead Back", "Bit Part"], **k)["doubt"]]
        self.assertEqual(names(), ["Main Qb", "Other Wideout"])                                             # catching prop
        self.assertEqual(names(who="Lead Back", mk="player_rush_yds"), ["Main Qb", "Lead Back"])            # rushing prop, his own doubt too

    def test_doubt_holds_then_clears(self):
        self.assertIn("waiting on Main Qb (Questionable)", why(look(ques=["Main Qb"])))
        self.assertIn("held till inside 12h", why(look(), 20))
        self.assertIsNone(why(look()))

    def test_out_is_judged_without_him(self):
        m = look(outs=["Other Wideout"])
        self.assertEqual(m["wo"], [4, 4])          # he missed the last 4
        self.assertIsNone(why(m))
        self.assertIn("doesn't land enough without a main teammate (0/4", why(look(outs=["Other Wideout"], pt=7.5)))
        self.assertIn("waiting on more games without Main Qb (0, needs 3)", why(look(outs=["Main Qb"])))

    def test_no_info_holds(self):
        self.assertTrue(why(None))


class Projection(unittest.TestCase):
    F = staticmethod(hot.NFL_STAT["player_reception_yds"][1])

    def vol(self, p="star wideout", mk="player_reception_yds", out=(), spread=None):
        st = stats(**{"other wideout": ("Other Wideout", "WR", log(tgt=9, rec=6, ryds=70))})["players"]
        return nm.volume(st[p], st[p]["g"], mk, {k: v for k, v in st.items() if k != p}, out, spread)["n"]

    def test_volume_moves_the_right_way(self):
        self.assertEqual(self.vol(), 8)
        self.assertGreater(self.vol(out={"other wideout"}), 8)
        self.assertEqual(self.vol(out={"lead back", "bit part"}), 8)
        self.assertGreater(self.vol("lead back", "player_rush_yds", spread=-7), 16)
        self.assertLess(self.vol("lead back", "player_rush_yds", spread=7), 16)

    def test_matchup_moves_the_chance(self):
        g = stats()["players"]["star wideout"]["g"]
        v = {"n": 8}
        soft, mid, hard = (nm.project(g, "player_reception_yds", self.F, 74.5, v, r)[1] for r in (1.3, 1, 0.7))
        self.assertTrue(soft > mid > hard)

    def test_curve(self):
        self.assertAlmostEqual(nm._over(40, 50, 30), 0.561, 2)
        self.assertEqual((round(nm._over(-0.5, 5, 3), 3), round(nm._over(900, 50, 5), 3)), (1.0, 0.0))

    def test_role_change_reads_workload(self):
        w, role = hot.role_window(log(range(12), tgt=lambda i: 9 if i < 7 else 3), NFL, "player_receptions")
        self.assertEqual((len(w), role), (7, {"from": 3.0, "to": 9.0, "g": 7, "what": "targets"}))
        self.assertIsNone(hot.role_window(log(range(12), tgt=lambda i: 9 if i < 7 else 7), NFL, "player_receptions")[1])
        self.assertIsNone(hot.role_window(log(range(12)), NFL)[1])


class Engine(unittest.TestCase):
    def build(self, st, out=()):
        mk = lambda o, u: [{"key": "player_receptions", "outcomes": [
            {"name": n, "description": "Star Wideout", "point": 5.5, "price": p} for n, p in (("Over", o), ("Under", u))]}]
        ev = {"id": "e", "sport_key": NFL, "home_team": "New York Jets", "away_team": "Buffalo Bills", "commence_time": START,
              "bookmakers": [{"key": k, "title": k, "markets": mk(1.95, 1.8)} for k in ("tab", "sportsbet", "pointsbetau")],
              "sharp": {"key": "pinnacle", "markets": mk(1.8, 2.05)}}
        return hot.build([ev], st, datetime.now(timezone.utc), "now", sport=NFL, out=out)

    def test_projection_reaches_the_chance_and_the_write_up(self):
        st = stats()
        it = self.build(st)["value"][0]
        self.assertEqual(it["nfl"]["proj"]["n"], 8)
        self.assertNotIn("proj", it)                       # the site's cards read that one as minutes
        self.assertIn("We project about 8 targets tonight", writeup.writeup(it))
        real, nm.project = nm.project, lambda *a, **k: (3.0, 0.05)
        try:
            self.assertLess(self.build(st)["items"][0]["prob"], it["prob"])
        finally:
            nm.project = real

    def test_a_broken_projection_never_stops_the_run(self):
        real, nm.volume = nm.volume, lambda *a, **k: 1 / 0
        try:
            self.assertTrue(self.build(stats())["items"])
        finally:
            nm.volume = real


if __name__ == "__main__":
    unittest.main()
