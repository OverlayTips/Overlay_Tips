"""Injury feed safeguard, with made-up bets and no network. Run: python -m unittest discover tests"""
import contextlib, io, json, os, sys, tempfile, types, unittest
from datetime import datetime, timedelta, timezone

TMP = tempfile.mkdtemp()
os.environ.update(OUT=TMP, NTFY_TOPIC="", NTFY_MEMBER_TOPIC="", INJ_STATE=TMP + "/nba.json", NFL_STATE=TMP + "/nfl.json")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import bet_log, devils_advocate as da, model_review as mr, value_alerts as va
import socket


def _no_network(*a, **k):
    raise RuntimeError("tests must not touch the network")


_REAL = socket.socket.connect, socket.create_connection, socket.getaddrinfo


def setUpModule():   # nothing here can post an alert...
    socket.socket.connect = socket.create_connection = socket.getaddrinfo = _no_network


def tearDownModule():   # ...and other test files get the real functions back
    socket.socket.connect, socket.create_connection, socket.getaddrinfo = _REAL

NBA, NFL = "basketball_nba", "americanfootball_nfl"
iso = lambda t: t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def bet(i, game="G1", sk=NBA, side="Over", src="hot-pin", edge=8, tag="", steam=False):
    return {"key": f"hot|{i}", "sel": f"Player {i} {side}", "game": game, "lg": "NFL" if sk == NFL else "NBA",
            "start": iso(datetime.now(timezone.utc) + timedelta(hours=5)), "price": 1.9, "book": "TAB", "edge": edge, "tag": tag,
            "emoji": "x", "sub": "", "add": "", "text": "", "why": [], "src_item": {"mates": {"ok": True}, "steam_test": steam, "l10": [8, 10]},
            "log": {"sport_key": sk, "ev": game, "desc": f"Player {i}", "mk": "player_points", "side": side, "point": 5.5, "src": src}}


class InjuryFeeds(unittest.TestCase):
    def setUp(self):
        va.FEED_HELD.clear()

    def at(self, name, field, upd):
        with open(f"{TMP}/{name}.json", "w") as f:
            json.dump({field: iso(upd), "injuries": {"1": {"n": "A B", "s": "Out"}}} if upd else {}, f)

    def test_feeds(self):
        syd = va.ZoneInfo("Australia/Sydney")
        t = lambda d, h, m=0: datetime(2026, 12, d, h, m, tzinfo=syd)
        for sk, name, field, now, upd, stale in (
                (NBA, "nba", "updated", t(28, 9), t(28, 8, 55), False),
                (NBA, "nba", "updated", t(28, 12), t(28, 8), True),        # died mid-morning
                (NBA, "nba", "updated", t(28, 23), t(28, 15, 50), False),  # asleep overnight: normal
                (NBA, "nba", "updated", t(28, 23), t(28, 9), True),        # asleep now, but died before it shut
                (NBA, "nba", "updated", t(29, 6, 30), t(28, 15, 50), False),   # first run of the day is often late
                (NBA, "nba", "updated", t(29, 7, 30), t(28, 15, 50), True),
                (NBA, "nba", "updated", t(28, 9), None, True),
                (NFL, "nfl", "at", t(28, 1), t(27, 13, 55), False),
                (NFL, "nfl", "at", t(28, 5), t(27, 13, 55), True)):
            self.at(name, field, upd)
            self.assertEqual(bool(va.feed_stale(sk, now)), stale, (sk, now, upd))

    def test_game_before_the_feed_opens(self):
        syd = va.ZoneInfo("Australia/Sydney")
        now = datetime(2026, 12, 26, 23, 0, tzinfo=syd)   # Saturday night, feed last ran 3:55pm
        self.at("nba", "updated", datetime(2026, 12, 26, 15, 55, tzinfo=syd))
        at = lambda h: iso(datetime(2026, 12, 27, h, 0, tzinfo=syd))
        self.assertTrue(va.feed_stale(NBA, now, at(4)))    # 4am matinee: no fresher injury news before tip
        self.assertFalse(va.feed_stale(NBA, now, at(11)))
        self.at("nfl", "at", datetime(2026, 12, 26, 13, 55, tzinfo=syd))
        self.assertTrue(va.feed_stale(NFL, now, at(1)))    # London game
        self.assertFalse(va.feed_stale(NFL, now, at(5)))   # normal Sunday slate

    def test_every_day_of_the_week_and_daylight_saving(self):
        syd = va.ZoneInfo("Australia/Sydney")
        for d in range(200):   # Oct to April: every weekday, both clock changes
            day = datetime(2026, 10, 1, tzinfo=syd) + timedelta(days=d)
            for sk, name, field, opens, shuts in ((NBA, "nba", "updated", 6, 16), (NFL, "nfl", "at", 3, 14)):
                self.at(name, field, day.replace(hour=shuts - 1, minute=50))
                for h in (shuts, 20, 23):
                    self.assertIsNone(va.feed_stale(sk, day.replace(hour=h, minute=30)), (sk, day, h))
                self.at(name, field, day.replace(hour=opens, minute=30))
                self.assertIsNone(va.feed_stale(sk, day.replace(hour=opens + 2)), (sk, day))
                self.assertTrue(va.feed_stale(sk, day.replace(hour=shuts - 1)), (sk, day))

    def test_other_leagues_unaffected(self):
        self.assertIsNone(va.feed_stale("basketball_nbl"))

    def test_only_good_props_count_as_held(self):
        old = va._bars
        for f in ("nba", "nfl"):
            with contextlib.suppress(FileNotFoundError):
                os.remove(f"{TMP}/{f}.json")
        try:
            va._bars = lambda *a: "too small an edge"
            self.assertEqual(va.refine(bet(1)), "too small an edge")
            self.assertFalse(va.FEED_HELD)
            va._bars = lambda *a: None
            self.assertIn("injury feed missing", va.refine(bet(1)))
        finally:
            va._bars = old

    def test_warning(self):
        sent, old = [], (va._push, va.TOPIC)
        va._push, va.TOPIC = lambda *a, **k: sent.append(a) or True, "x"
        t0 = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)
        run = lambda st, m, down: (va.FEED_HELD.clear(), va.FEED_HELD.update({"NBA": "injury feed missing (NBA)"} if down else {}),
                                   va.feed_warning(st, t0 + timedelta(minutes=m)))
        try:
            st = {}
            run(st, 0, True); run(st, 5, False); run(st, 10, True); run(st, 20, True)
            self.assertEqual(len(sent), 0)   # blips
            run(st, 25, True); run(st, 30, True); run(st, 300, True)
            self.assertEqual(len(sent), 1)   # once a day
        finally:
            va._push, va.TOPIC = old

    def test_nothing_else_changes(self):
        """Fresh feeds: the same answer as the rules alone, for every kind of pick. Dead feeds: only NBA/NFL props are held."""
        import itertools
        for f, k in (("nba", "updated"), ("nfl", "at")):
            self.at(f, k, datetime.now(timezone.utc))
        picks = [{**(b := bet(i, sk=sk, side=side, src=src, edge=edge)), "log": {**b["log"], "desc": b["log"]["desc"] if prop else ""}}
                 for i, (sk, side, src, edge, prop) in enumerate(itertools.product(
                     (NBA, NFL, "basketball_nbl", "tennis_atp"), ("Over", "Under"), ("pin", "hot-pin", "fd", "news"), (3, 6, 12), (True, False)))]
        picks.append({"key": "race|x", "log": None, "price": 3, "edge": 9})
        fresh = [va.refine(p, [9, 12]) for p in picks]
        self.assertEqual(fresh, [va._bars(p, [9, 12]) for p in picks])
        self.assertTrue(any(x is None for x in fresh))
        for f in ("nba", "nfl"):
            os.remove(f"{TMP}/{f}.json")
        for p, was in zip(picks, fresh):
            lg = p.get("log") or {}
            hit = was is None and lg.get("desc") and lg.get("sport_key") in (NBA, NFL)
            now = va.refine(p, [9, 12])
            self.assertTrue("injury feed" in now if hit else now == was, (p["key"], was, now))

    def test_broken_files_hold(self):
        ok = iso(datetime.now(timezone.utc))
        for junk in ("", "{", "[]", "[1]", "5", '"x"', '{"updated": "yesterday", "injuries": {"1": {}}}', '{"updated": 5, "injuries": {"1": {}}}',
                     '{"updated": "%s"}' % ok, '{"updated": "%s", "injuries": {}}' % ok,
                     '{"updated": "2099-01-01T00:00:00Z", "injuries": {"1": {}}}', '{"updated": null}'):
            with open(TMP + "/nba.json", "w") as f:
                f.write(junk)
            self.assertIn("injury feed", va.feed_stale(NBA), junk)

    def test_every_alert_path(self):
        """The real collect(), not a stand-in: news picks, hot props and odds-tracker props all stop on a dead feed."""
        import picks
        now = datetime.now(timezone.utc)
        keep, dec = (va._bars, va.team_map), picks.decrypt_with_key
        va._bars, va.team_map, picks.decrypt_with_key = lambda *a: None, lambda h: {}, lambda b, k: b["ct"]
        os.environ["ODDS_ALERTS_KEY"] = "k"
        try:
            for sk, lg, name, field in ((NBA, "NBA", "nba", "updated"), (NFL, "NFL", "nfl", "at")):
                v = {"player": "Hot Prop", "stat": "Points", "line": "Over 5.5", "point": 5.5, "side": "Over", "price": 1.9, "book": "TAB",
                     "sk": sk, "lg": lg, "start": iso(now + timedelta(hours=5)), "value": 9.0, "l10": [9, 10], "msrc": "pin", "mk": "m",
                     "ev": "e", "desc": "Hot Prop", "game": "X @ Y", "prob": .6, "mkt": .58, "prices": {}, "games": [], "l5": [1, 1],
                     "vs": [0, 0], "avg": 9}
                va.NEWS_SEEN["Star"] = now.isoformat()
                news = {**v, "player": "News Prop", "desc": "News Prop", "msrc": "mkt",
                        "news": {"n": "Star", "value": 12.0, "prob": .6, "avg": 9, "with": 5, "g": 3}}
                o = {"game": "X @ Y", "market": "Points", "pick": "Odds Prop Over 5.5", "edge_pct": 9.0, "price": 1.9, "book": "TAB",
                     "fair": 1.7, "fair_src": "pin", "sport_key": sk, "sport": lg, "start": v["start"], "desc": "Odds Prop", "mk": "m",
                     "side": "Over", "point": 5.5, "ev": "e", "form": [9, 10]}
                with open(TMP + "/hot.json", "w") as f:
                    json.dump({"value": [v], "news": [news], "items": []}, f)
                with open(TMP + "/picks.json", "w") as f:
                    json.dump({"ct": {"overlays": [o]}}, f)
                for upd, want in ((now, {"Hot Prop", "News Prop", "Odds Prop"}), (now - timedelta(days=3), set()), (None, set())):
                    self.at(name, field, upd)
                    with contextlib.redirect_stdout(io.StringIO()):
                        got = {p["log"]["desc"] for p in va.collect(now)}
                    self.assertEqual(got, want, (lg, upd))
        finally:
            (va._bars, va.team_map), picks.decrypt_with_key = keep, dec
            os.environ.pop("ODDS_ALERTS_KEY")

    def test_warning_across_separate_runs(self):
        """Every step is its own Python process running the real main(), with only the saved state file between them."""
        import subprocess
        d = tempfile.mkdtemp()
        here = os.path.dirname(os.path.abspath(__file__))
        code = """
import json, sys
from datetime import datetime, timedelta, timezone
sys.path.insert(0, sys.argv[1])
import value_alerts as va, bet_log
mins, down = int(sys.argv[2]), sys.argv[3] == "down"
class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        t = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc) + timedelta(minutes=mins)
        return t.astimezone(tz) if tz else t.replace(tzinfo=None)
va.datetime = Clock
sent = []
va._push = lambda topic, title, *a, **k: sent.append(title) or True
va.TOPIC = "x"
bet_log.muted = lambda: set()
for n in ("race_morning", "news_track", "send_arbs", "bet_of_day"):
    setattr(va, n, lambda *a, **k: None)
va._bars = lambda *a: None
def collect(now):   # one good prop waiting on the feed (only its hold matters here, so it never goes on to be sent)
    va.refine({"log": {"sport_key": "basketball_nba", "desc": "A B"}, "start": "2026-12-28T05:00:00Z"})
    return []
va.collect = collect
t = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc) + timedelta(minutes=mins) - (timedelta(days=2) if down else timedelta(0))
with open(va.FEEDS["basketball_nba"][1], "w") as f:
    json.dump({"updated": t.isoformat(), "injuries": {"1": {}}}, f)
va.main()
print("SENT", len([x for x in sent if "on hold" in x]))
"""
        def run(mins, feed):
            r = subprocess.run([sys.executable, "-c", code, os.path.join(here, "..", "scripts"), str(mins), feed], capture_output=True, text=True,
                               env={**os.environ, "OUT": d, "INJ_STATE": d + "/nba.json", "PYTHONDONTWRITEBYTECODE": "1"})
            self.assertEqual(r.returncode, 0, r.stderr)
            return int(r.stdout.rsplit("SENT", 1)[1])
        steps = [(0, "down", 0), (10, "down", 0), (15, "down", 1), (20, "down", 0),      # warns once at 15 minutes
                 (25, "up", 0), (30, "down", 0), (50, "down", 0),                          # back, then down again the same day: no second push
                 (24 * 60, "up", 0), (24 * 60 + 5, "down", 0), (24 * 60 + 10, "up", 0),   # next day, a blip
                 (24 * 60 + 15, "down", 0), (24 * 60 + 25, "down", 0),                    # the clock starts again after the blip...
                 (24 * 60 + 30, "down", 1), (24 * 60 + 35, "down", 0)]                    # ...and a new outage warns
        self.assertEqual([run(m, f) for m, f, _ in steps], [w for *_, w in steps])

    def test_timestamp_formats(self):
        now = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)   # 11am Melbourne
        for ts, stale in (("2026-12-27T23:55:00Z", False), ("2026-12-27T23:55:00+00:00", False), ("2026-12-28T10:55:00+11:00", False),
                          ("2026-12-27T23:55:00", False),              # no zone = UTC
                          ("2026-12-28T00:01:00Z", False),             # a minute of clock drift
                          ("2026-12-28T00:03:00Z", True), ("2026-12-28T00:59:00Z", True), ("2027-12-28T00:00:00Z", True),   # future
                          ("2026-12-28T10:55:00", True),               # local time written without its zone reads as the future
                          ("2026-12-27T20:59:00Z", True), ("2026-12-28", False), ("28/12/2026", True), ("", True), (None, True),
                          (1798416000, True), ([], True), ({}, True), ("NaN", True)):
            with open(TMP + "/nba.json", "w") as f:
                json.dump({"updated": ts, "injuries": {"1": {}}}, f)
            self.assertEqual(bool(va.feed_stale(NBA, now)), stale, ts)

    def test_clock_changes_hour_by_hour(self):
        """The days around both changes (4 Oct 2026, 4 Apr 2027): 30-minute-old news is fine at any minute, a day-old feed never is."""
        for y, m, d in ((2026, 10, 3), (2027, 4, 3)):
            t = datetime(y, m, d, tzinfo=timezone.utc)
            for i in range(0, 60 * 48, 5):
                now = t + timedelta(minutes=i)
                for sk, name, field in ((NBA, "nba", "updated"), (NFL, "nfl", "at")):
                    self.at(name, field, now - timedelta(minutes=30))
                    self.assertIsNone(va.feed_stale(sk, now), now)
                    self.at(name, field, now - timedelta(hours=28))
                    self.assertTrue(va.feed_stale(sk, now), now)

    def test_damaged_warning_timer_still_warns(self):
        old = va._push, va.TOPIC
        t0 = datetime(2026, 12, 28, tzinfo=timezone.utc)
        try:
            va.TOPIC = "x"
            for junk in (None, {}, {"since": None}, {"since": "junk"}, {"since": 5}, {"since": "2030-01-01T00:00:00+00:00"}, "x", []):
                sent = []
                va._push = lambda *a, **k: sent.append(a) or True
                st = {"feedbad|NBA": junk}
                va.FEED_HELD.update(NBA="injury feed missing (NBA)")
                for m in (0, 16):
                    va.feed_warning(st, t0 + timedelta(minutes=m))
                self.assertEqual(len(sent), 1, junk)
        finally:
            va._push, va.TOPIC = old

    def test_failed_push_is_logged_and_retried(self):
        old = va.TOPIC, va.urllib.request.urlopen
        t0 = datetime(2026, 12, 28, tzinfo=timezone.utc)

        def boom(e):
            def f(*a, **k):
                raise e
            return f
        good = lambda *a, **k: io.BytesIO(b"{}")
        try:
            va.TOPIC = "x"
            st = {}
            va.FEED_HELD.update(NBA="injury feed missing (NBA)", NFL="injury feed missing (NFL)")
            va.feed_warning(st, t0)
            for i, e in enumerate((va.urllib.error.HTTPError("u", 500, "down", {}, io.BytesIO(b"down")), TimeoutError("slow"),
                                   va.urllib.error.URLError("no route"))):
                va.urllib.request.urlopen = boom(e)
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    va.feed_warning(st, t0 + timedelta(minutes=20 + i))
                log = out.getvalue()
                self.assertNotIn("pushed:", log)
                self.assertEqual((log.count("NBA props are on hold and the warning push failed"), log.count("NFL props are on hold and the warning push failed")), (1, 1))
                self.assertFalse([k for k in st if k.startswith("feedwarn")])
            va.urllib.request.urlopen = good
            with contextlib.redirect_stdout(io.StringIO()) as out:
                va.feed_warning(st, t0 + timedelta(minutes=30))
            self.assertEqual(out.getvalue().count("pushed:"), 2)
        finally:
            va.TOPIC, va.urllib.request.urlopen = old

    def test_not_judged_by_the_model_review(self):
        self.assertFalse(mr.usable_skip({"why": "injury feed missing (NBA)"}))


if __name__ == "__main__":
    unittest.main()
