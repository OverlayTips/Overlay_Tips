"""NBA teammate check: who's out or in doubt, and how he goes without them. Made-up players, no network."""
import contextlib, io, json, os, sys, tempfile, types, unittest
from datetime import date, datetime, timedelta, timezone

TMP = tempfile.mkdtemp()
os.environ.setdefault("OUT", TMP)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import injuries, model_review as mr, teammates as tm, value_alerts as va, writeup

NBA = "basketball_nba"
DAY = lambda i: (date.today() - timedelta(days=2 * i + 1)).isoformat()   # i = games ago
iso = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")


def log(pts, mins=36, games=range(20)):
    """Rows [date, opp, @/vs, min, pts, reb, ast, 3pm, blk, stl, tov, team]; pts = a number or a function of games ago."""
    return [[DAY(i), f"T{i}", "vs", mins, pts(i) if callable(pts) else pts, 5, 5, 1, 0, 1, 2, "PHI"] for i in games]


def stats(**logs):
    names = {"guard": "Star Guard", "lebron": "Big Forward", "embiid": "Big Center", "bench": "Bench Guy", "other": "Other Team"}
    players = {k: {"n": names[k], "id": i, "team": "LAC" if k == "other" else "PHI", "pos": "G", "g": g} for i, (k, g) in enumerate(logs.items())}
    return {"players": players, "by": {v["n"]: k for k, v in players.items()}, "teams": {"Philadelphia 76ers": "PHI", "Los Angeles Clippers": "LAC"}}


def avail(inj=None, confirmed=(), starters=()):
    a = injuries.Availability("/nope", "/nope")
    a.inj = {injuries.key(n): s for n, s in (inj or {}).items()}
    a.confirmed, a.starters, a.ok = set(confirmed), {injuries.key(n) for n in starters}, True
    return a


GAME = "Philadelphia 76ers @ Los Angeles Clippers"
look = lambda st, av, side="Under", pt=26.5: tm.look("Star Guard", side, pt, "player_points", GAME, st, av)
# scores 32 in the 6 games both bigs missed, 20 with them
MAXEY = stats(guard=log(lambda i: 32 if i < 6 else 20), lebron=log(25, 34, range(6, 20)), embiid=log(25, 30, range(6, 20)),
              bench=log(6, 12), other=log(20, 36))


def pick(st, av, side="Under", hours=4, path="odds"):
    """The same prop as each path really builds it, through its own annotate step."""
    start = iso(datetime.now(timezone.utc) + timedelta(hours=hours))
    o = {"desc": "Star Guard", "side": side, "point": 26.5, "mk": "player_points", "game": GAME, "start": start, "price": 1.98, "why": "Form: x"}
    if path == "odds":
        o.update(sport_key=NBA, prop={"team": "PHI"}, book="TAB", fair=1.86, fair_src="pin", edge_pct=6.6, pick="Star Guard Under 26.5")
    else:
        o.update(sk=NBA, team="PHI")
        o.pop("side")
        side = "Over"
    tm.annotate([o], st, av)
    return {"src_item": o, "start": start, "price": 1.98, "edge": 6.6,
            "log": {"sport_key": NBA, "desc": "Star Guard", "side": side, "mk": "player_points", "src": "pin", "point": 26.5, "ev": "e"}}


class Look(unittest.TestCase):
    def test_the_maxey_case(self):
        m = look(MAXEY, avail({"Big Forward": "Out", "Big Center": "Doubtful", "Bench Guy": "Questionable", "Other Team": "Out"}))
        self.assertEqual([x["n"] for x in m["out"]], ["Big Forward"])
        self.assertEqual([x["n"] for x in m["doubt"]], ["Big Center"])     # not the bench player, not the other team
        self.assertEqual((m["wo"], m["avg"], m["with"]), ([0, 6], 32.0, 20.0))
        self.assertFalse(m["ok"])

    def test_doubt_settles_when_the_lineup_is_in(self):
        inj = {"Big Center": "Questionable"}
        starts = look(MAXEY, avail(inj, ["PHI"], ["Big Center", "Star Guard"]))
        sits = look(MAXEY, avail(inj, ["PHI"], ["Star Guard"]))
        self.assertEqual((starts["doubt"], starts["out"]), ([], []))
        self.assertEqual((sits["doubt"], [x["n"] for x in sits["out"]]), ([], ["Big Center"]))

    def test_two_out_means_games_without_both(self):
        st = stats(guard=log(20), lebron=log(20, 34, range(8, 20)), embiid=log(20, 34, list(range(0, 4)) + list(range(10, 20))))
        m = look(st, avail({"Big Forward": "Out", "Big Center": "Out"}))
        self.assertEqual(m["wo"][1], 4)   # games 4-7 only

    def test_teammate_games_for_an_old_team_dont_count(self):
        st = stats(guard=log(20), lebron=[[g[0], "ZZZ", *g[2:]] for g in log(20, 34)])   # same dates, different opponent
        self.assertEqual(look(st, avail({"Big Forward": "Out"}))["wo"][1], 15)

    def test_his_own_doubt_and_not_probable(self):
        self.assertEqual([x["n"] for x in look(MAXEY, avail({"Star Guard": "Questionable", "Big Center": "Probable"}))["doubt"]], ["Star Guard"])

    def test_cant_tell(self):
        self.assertIsNone(look(MAXEY, None))
        self.assertIsNone(tm.look("Nobody", "Under", 5, "player_points", GAME, MAXEY, avail()))


class Rule(unittest.TestCase):
    def setUp(self):
        self.old = va.availability
        va.availability = lambda: None

    def tearDown(self):
        va.availability = self.old

    def why(self, *a, **k):
        return va.mates_rule(pick(*a, **k))

    def test_both_paths(self):
        for path in ("odds", "hot"):
            self.assertIn("waiting on Big Center (Doubtful)", self.why(MAXEY, avail({"Big Forward": "Out", "Big Center": "Doubtful"}), path=path), path)
            self.assertIsNone(self.why(MAXEY, avail({"Bench Guy": "Out"}), path=path), path)
            self.assertIsNone(self.why(MAXEY, avail(), path=path, hours=11))
            self.assertIn("waiting on Big Center", self.why(MAXEY, avail({"Big Center": "Doubtful"}), path=path, hours=11))
            self.assertIn("held till inside 12h", self.why(MAXEY, avail(), path=path, hours=14))
            self.assertIsNone(self.why(MAXEY, avail({}, ["PHI"]), path=path, hours=14))

    def test_judged_without_them(self):
        av = avail({"Big Forward": "Out", "Big Center": "Out"})
        self.assertIn("doesn't land enough without a main teammate (0/6", self.why(MAXEY, av))
        self.assertIsNone(self.why(MAXEY, av, path="hot"))   # the Over goes 6 from 6
        few = stats(guard=log(20), lebron=log(20, 34, range(3, 20)))
        self.assertIn("waiting on more games without Big Forward (3, needs 5)", self.why(few, avail({"Big Forward": "Out"})))

    def test_no_info_waits_for_the_lineup(self):
        p = pick(MAXEY, None)
        for f in ("nba.json",):
            with open(os.path.join(TMP, f), "w") as fh:
                json.dump({"updated": iso(datetime.now(timezone.utc)), "injuries": {"1": {}}}, fh)
        old = va.FEEDS
        va.FEEDS = {**old, NBA: (old[NBA][0], TMP + "/nba.json", *old[NBA][2:])}
        try:
            self.assertIn("waiting on teammate info", va.mates_rule(p))
            va.availability = lambda: avail({}, ["PHI"])
            self.assertIsNone(va.mates_rule(p))
            va.availability = lambda: None
            os.remove(TMP + "/nba.json")
            self.assertIn("injury feed missing", va.mates_rule(p))   # so the feed warning still fires
        finally:
            va.FEEDS = old

    def test_only_nba_props(self):
        for lg in ({"sport_key": "americanfootball_nfl"}, {"sport_key": "basketball_nbl"}, {"desc": ""}, {"src": "news"}):
            p = pick(MAXEY, avail({"Big Center": "Doubtful"}))
            p["log"].update(lg)
            self.assertIsNone(va.mates_rule(p), lg)

    def test_part_of_the_real_rules_and_steam_doesnt_skip_it(self):
        p = pick(MAXEY, avail({"Big Center": "Doubtful"}))
        self.assertIn("waiting on Big Center", va._bars(p, [10, 15]))
        p["src_item"]["steam"] = {"pct": 5}
        old, va.steamed = va.steamed, lambda x: True
        try:
            self.assertIn("waiting on Big Center", va._bars(p, [10, 15]))
        finally:
            va.steamed = old

    def test_model_review_ignores_waits(self):
        self.assertFalse(mr.usable_skip({"why": "waiting on Big Center (Doubtful)"}))
        self.assertTrue(mr.usable_skip({"why": "doesn't land enough without a main teammate (0/6 without X)"}))


class Words(unittest.TestCase):
    def test_write_up_names_everyone(self):
        o = pick(MAXEY, avail({"Big Forward": "Out", "Big Center": "Doubtful"}))["src_item"]
        w = o["why"]
        self.assertTrue(w.startswith("Form: x"))
        self.assertIn("Big Forward is out. In 6 games without him, Guard has averaged 32.0 (20.0 with him) and the Under has landed 0 of 6.", w)
        self.assertIn("Still up in the air: Big Center (doubtful).", w)
        n = w.count("Teammates")
        tm.annotate([o], MAXEY, avail({"Big Forward": "Out", "Big Center": "Doubtful"}))
        self.assertEqual(o["why"].count("Teammates"), n)

    def test_nothing_to_say(self):
        self.assertEqual(pick(MAXEY, avail())["src_item"]["why"], "Form: x")

    def test_real_odds_tracker_write_up(self):
        o = pick(MAXEY, avail({"Big Forward": "Out"}))["src_item"]
        o["why"] = writeup.overlay_writeup(o, {NBA: MAXEY})
        self.assertIn("Verdict", o["why"])
        tm.annotate([o], MAXEY, avail({"Big Forward": "Out"}))
        self.assertIn("🚑 Teammates: Big Forward is out", o["why"])


if __name__ == "__main__":
    unittest.main()
