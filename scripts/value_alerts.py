"""Instant value-bet alerts: push each NEW value pick to Jayden's phone (ntfy) right after an odds update.

Reads, from the odds-data folder the odds workflow just wrote:
  hot.json    -> "value" list (NBA, NBL and NFL player props priced above the market-led fair price)
  picks.json  -> overlays (encrypted with ODDS_ALERTS_KEY)
Remembers what it already sent in alerted.json (kept on the odds-data branch), so each pick alerts once.
A pick alerts again only if its edge has grown by 3+ points or the price is up by 5c+ (marked "⬆️ Better price").

Env: NTFY_TOPIC (required to send), ODDS_ALERTS_KEY (optional, for overlays), OUT (default odds-data),
     TEST=1 sends a test push and exits.
"""
import json, os, re, sys, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

OUT = os.environ.get("OUT", "odds-data")
TOPIC = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("NTFY_TOPIC", ""))
MEMBER_TOPIC = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("NTFY_MEMBER_TOPIC", ""))   # VIP members' channel
SYD = ZoneInfo("Australia/Sydney")
SITE = "https://overlay.tips"
FOOT = "Overlay Tips | 18+ Gamble responsibly"
MIN_VALUE = 3.0      # % edge needed to alert
# Sports bets only alert when the price beats a SHARP line (Pinnacle, else FanDuel, margin off) by MIN_VALUE+.
# Hot stats picks are rated on the sharp edge, not our form model's (the model can only make a pick smaller).
# Racing is exempt: it's rated against Betfair's Hub model, there's no Pinnacle/FanDuel line. SHARP_ONLY=0 turns it off.
SHARP_ONLY = os.environ.get("SHARP_ONLY", "1") != "0"
# Leagues no sharp book prices props for. NBL: Pinnacle/FanDuel don't post NBL props, so the sharp-only rule
# (2 Dec) blocked nearly every NBL alert, and NBL props were the best market in the log (9-3, +4.9% CLV).
# These alert against the Aussie market instead, on a higher bar; the bet log's CLV mutes still police them.
SHARP_EXEMPT = {x.strip() for x in os.environ.get("SHARP_EXEMPT", "basketball_nbl").split(",") if x.strip()}
EXEMPT_MIN = float(os.environ.get("EXEMPT_MIN", "6.0"))
# NBL game bets (H2H / line / total) went 4-8, -13.1u to 25 Dec 2026: off until switched back on (NBL_GAMES=1)
NBL_GAMES = os.environ.get("NBL_GAMES", "0") == "1"
STALE_STATS = {}   # {sport_key: last good update}, from hot.json: leagues whose box scores stopped coming in
SHARP_NAME = {"pin": "Pinnacle", "fd": "FanDuel"}
REALERT_PRICE = 0.05   # same pick alerts again only when the price is up this much (or the edge is up 3+ points)
MAX_PRICE = float(os.environ.get("MAX_PRICE", "3.5"))   # sports bets over this price never alert (racing exempt); Kelly staking already shrinks longer-odds stakes
DISCORD = SITE + "/discord.html"
NEWS_MIN_UNITS = float(os.environ.get("NEWS_MIN_UNITS", "1.5"))   # late news check (Google search via Gemini): founder picks + alerts staked this big
GEMINI_HOLD_PROPS = os.environ.get("GEMINI_HOLD_PROPS", "0") == "1"   # Gemini PASS on a prop: hold it (1) or just flag it (0)
GEMINI_PER_DAY = int(os.environ.get("GEMINI_PER_DAY", "200"))   # Gemini calls a day from the alerts (free tier cap is per day)
BOTH_PASS_SILENT = os.environ.get("BOTH_PASS_SILENT", "1") != "0"   # Gemini AND Claude end on PASS: no alert to anyone, just logged
CLAUDE_BACK_ONLY = os.environ.get("CLAUDE_BACK_ONLY", "1") != "0"   # only post bets Claude says BACK to (to 27 Dec: BACK beat the close 88%, PASS 59% and -11.6U)
CLAUDE_PER_DAY = int(os.environ.get("CLAUDE_PER_DAY", "150"))   # Claude debate calls a day (caps the Anthropic bill)
MIN_FORM = float(os.environ.get("MIN_FORM", "0.6"))   # player props: he must have landed this side in 60%+ of his last 15
MIN_FORM_GAMES = 3
UNDER_MIN_GAMES = int(os.environ.get("UNDER_MIN_GAMES", "8"))   # Unders: a short sample is often a minutes limit / injury stretch


def backed(form):
    """False when the player's own numbers go against the bet (price value alone isn't enough to alert)."""
    if not form or len(form) < 2 or (form[1] or 0) < MIN_FORM_GAMES:
        return True   # no stats to judge it on (game markets, players we don't have logs for)
    return form[0] / form[1] >= MIN_FORM


# Tighter bars for the markets the bet log showed leaking (first week: game H2H 8-23, Nations League 0-9,
# Pts + Reb 5-9, main-line Overs 17-18 while Unders and ladders made the money)
GAME_MIN = float(os.environ.get("GAME_MIN", "5.0"))     # game markets: Pinnacle-priced only, this much edge
COMBO_MIN = float(os.environ.get("COMBO_MIN", "4.5"))   # Pts + Reb / Pts + Ast props
OVER_FORM = float(os.environ.get("OVER_FORM", "0.7"))   # main-line Overs: this hit rate over his last 15...
OVER_MIN = float(os.environ.get("OVER_MIN", "6.0"))     # ...or this much edge
COMBO = {"player_points_rebounds", "player_points_assists"}
# NFL props (Nov 2026 bet log: 41-51, -25u on +3.8% "CLV"). The CLV there was mostly the alert's own edge
# against an Aussie-consensus fair that never moved, so it proved nothing. Yardage ladders (0-4 rush yds,
# 4-9 rec yds) and passing TDs did most of the damage. NFL now needs a Pinnacle fair price and a bigger edge.
NFL_MIN = float(os.environ.get("NFL_MIN", "5.0"))
NFL_BLOCK = {"player_pass_tds", "player_rush_yds", "player_reception_yds"}   # blocked as ladders (N+)
NFL_BLOCK_ALL = {"player_pass_tds"}                                          # blocked on every line
# Overs priced only by our form model (no Pinnacle/FanDuel line) overrated by ~5-6 pts in the 18-30 Nov verdict
# review (158 spots, 51% hit vs 57% rated). They now need this much edge against the market's no-vig price too.
# In that review: market edge 5%+ went 25-11 (+18% ROI), under 5% about -8%.
MODEL_OVER_MKT = float(os.environ.get("MODEL_OVER_MKT", "5.0"))
SHARP_SRC = {"pin", "fd"}


# ---- CLV rules (Dec 2026) ----
# Sharp move: Pinnacle/FanDuel's fair price on our side shortened STEAM_PCT%+ in the last few hours at the same line,
# and the Aussie bookie hasn't followed. That's the most reliable CLV there is, so it alerts on a smaller edge.
STEAM_PCT = float(os.environ.get("STEAM_PCT", "2"))
STEAM_MIN = float(os.environ.get("STEAM_MIN", "2.5"))
DRIFT_PCT = float(os.environ.get("DRIFT_PCT", "3"))      # sharp price drifting AWAY from our side this much: skip
# Early lines: Pinnacle's props open on low limits and move a lot, so far out it needs a bigger edge,
# unless FanDuel agrees or the sharp line is already moving our way
EARLY_HOURS = float(os.environ.get("EARLY_HOURS", "12"))
EARLY_MIN = float(os.environ.get("EARLY_MIN", "6"))
EARLY_HOLD = os.environ.get("EARLY_HOLD", "1") != "0"
# Record to 27 Dec: FanDuel-priced bets -21.6U over 204 (beat the close 80%, but not paying); Pinnacle-priced +117.7U.
# Every prop needs Pinnacle's line now. FanDuel ones still get logged as skips, so they keep being graded on CLV.
PROPS_PIN_ONLY = os.environ.get("PROPS_PIN_ONLY", "1") != "0"
OVERS_PIN_ONLY = os.environ.get("OVERS_PIN_ONLY", "1") != "0"
# Unders: late news (limits lifted, teammates out, a starting spot) mostly pushes numbers up, so Unders bleed CLV
UNDER_EDGE = float(os.environ.get("UNDER_EDGE", "4.5"))


def steam(x):
    """The sharp-move record on a source item (picks.sharp_move), or {}."""
    return (x or {}).get("steam") or {}


def steamed(x):
    return (steam(x).get("pct") or 0) >= STEAM_PCT


def floor(x):
    """Minimum edge to alert: lower when the sharp line has just moved our way."""
    return min(MIN_VALUE, STEAM_MIN) if steamed(x) else MIN_VALUE


def second_sharp(p):
    """Edge (%) against the OTHER sharp book's fair price (FanDuel when Pinnacle set it), or None."""
    v = p.get("src_item") or {}
    if v.get("fair2"):
        return (p["price"] / v["fair2"] - 1) * 100
    if v.get("mkt2"):
        return (p["price"] * v["mkt2"] - 1) * 100
    return None


MATES_GATE = os.environ.get("MATES_GATE", "1") != "0"
MATES_HOURS = float(os.environ.get("MATES_HOURS", "12"))   # no earlier than this, sharp moves included (EARLY_HOURS already holds the rest)
MATES_GAMES = int(os.environ.get("MATES_GAMES", "5"))     # games without the missing teammates needed to judge him on
MATES_GAMES_NFL = int(os.environ.get("MATES_GAMES_NFL", "3"))   # same for the NFL, where a whole season is 17
MATES_SPORTS = {"basketball_nba", "americanfootball_nfl"}


def mates_rule(p):
    """NBA + NFL props: why the teammate picture stops this one, or None. "waiting on" / "held till" = it comes back every run."""
    lg, v = p.get("log") or {}, p.get("src_item") or {}
    if not (MATES_GATE and lg.get("desc") and lg.get("sport_key") in MATES_SPORTS) or lg.get("src") == "news":
        return None
    m = v.get("mates")
    nfl = lg["sport_key"] == "americanfootball_nfl"
    if not m and nfl:
        return feed_hold(lg["sport_key"], p.get("start")) or "waiting on teammate info (not available for him)"
    if not m:   # couldn't check: only go once his lineup's confirmed
        t, av = v.get("team") or (v.get("prop") or {}).get("team"), availability()
        if t and av is not None and t in av.confirmed:
            return None
        # a dead injury feed is why: say so, so it sets off that warning
        return feed_hold(lg["sport_key"], p.get("start")) or "waiting on teammate info (not available for him)"
    if not m.get("ok"):
        try:
            hrs = (datetime.fromisoformat(p["start"].replace("Z", "+00:00")) - datetime.now(timezone.utc)).total_seconds() / 3600
        except Exception:
            hrs = 99
        if hrs > MATES_HOURS:
            return f"held till inside {MATES_HOURS:g}h, when the injury reports are in ({hrs:.0f}h out)"
        if m.get("doubt"):
            return "waiting on " + ", ".join(f"{x['n']} ({x['s']})" for x in m["doubt"])
    if m.get("out"):
        who, (h, n) = ", ".join(x["n"] for x in m["out"]), m.get("wo") or [0, 0]
        need = MATES_GAMES_NFL if nfl else MATES_GAMES
        if n < need:
            return f"waiting on more games without {who} ({n}, needs {need})"
        if h / n < MIN_FORM:
            return f"doesn't land enough without a main teammate ({h}/{n} without {who})"
    return None


def clv_rules(p):
    """Why this pick fails the CLV rules, or None."""
    v, lg = p.get("src_item") or {}, p.get("log") or {}
    sm = steam(v)
    if (sm.get("pct") or 0) <= -DRIFT_PCT:
        return f"sharp line drifting away from it ({sm['pct']:+.1f}% in the last few hours)"
    if steamed(v):
        return None   # the sharp money's coming our way: the other bars don't apply
    if lg.get("side") == "Under" and lg.get("desc") and p["edge"] < UNDER_EDGE:
        return f"Under under {UNDER_EDGE:g}% edge"
    try:
        hrs = (datetime.fromisoformat(p["start"].replace("Z", "+00:00")) - datetime.now(timezone.utc)).total_seconds() / 3600
    except Exception:
        hrs = 0
    # Record: bets 12h+ out broke even (ROI -0.1%) v +5-8% inside 12h. Hold them; the pick comes back each run and
    # alerts once it's inside EARLY_HOURS if the edge is still there. EARLY_HOLD=0 goes back to the 6% early bar.
    if hrs > EARLY_HOURS:
        if EARLY_HOLD:
            return f"held till inside {EARLY_HOURS:g}h ({hrs:.0f}h out, early bets break even)"
        if p["edge"] < EARLY_MIN:
            e2 = second_sharp(p)
            if e2 is None or e2 < MIN_VALUE:
                return (f"{hrs:.0f}h out on {p['edge']:.1f}% (early lines need {EARLY_MIN:g}%, "
                        + ("or FanDuel agreeing)" if e2 is None else f"FanDuel only {e2:+.1f}%)"))
    # Old NBA gate (wait for the confirmed lineup), only used when mates_rule is switched off (MATES_GATE=0). It never saw
    # odds-tracker props: they don't carry the team where it looks.
    if LINEUP_GATE and not MATES_GATE and lg.get("desc") and lg.get("sport_key") == "basketball_nba" and v.get("team"):
        av = availability()
        if av is not None and v["team"] not in av.confirmed:
            return f"waiting for {v['team']}'s confirmed lineup"
    # Record: FanDuel-priced bets -5.4% ROI, Overs the weakest side: an Over needs Pinnacle's line
    if OVERS_PIN_ONLY and lg.get("desc") and lg.get("side") == "Over" \
            and str(lg.get("src") or "").replace("hot-", "") == "fd":
        return "Over priced off FanDuel only (Overs need Pinnacle)"
    return None


NEWS_FRESH_H = float(os.environ.get("NEWS_FRESH_H", "3"))      # news picks only within 3h of the player first showing Out
NEWS_ALERT_MIN = float(os.environ.get("NEWS_ALERT_MIN", "8"))
NEWS_SEEN = {}   # {player ruled out: when we first saw him Out}, kept in alerted.json["news_seen"]


def news_track(state, now):
    """Remember when each NBA player first showed up Out, so news picks only fire while the news is fresh.
    The first run ever stamps everyone already out as old news, so a deploy doesn't fire a backlog."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import injuries
        outs = set(injuries.Availability().out_names)
    except Exception as e:
        print(f"::warning::news tracker: {e}")
        return
    ns = state.get("news_seen")
    seen = {n: t for n, t in ((ns or {}).get("seen") or {}).items() if n in outs}
    for n in outs:
        if n not in seen:
            seen[n] = "2000-01-01T00:00:00+00:00" if ns is None else now.isoformat()
            if ns is not None:
                print(f"news: {n} newly Out")
    state["news_seen"] = {"at": now.isoformat(), "seen": seen}
    NEWS_SEEN.clear()
    NEWS_SEEN.update(seen)
    try:   # NFL: nfl_alerts.py stamps when each player first showed up out / doubtful / inactive
        nfl = (load(os.environ.get("NFL_STATE", "alerts-state/nfl_state.json"), {}) or {}).get("outs") or {}
        for n, x in nfl.items():
            if x.get("since"):
                NEWS_SEEN[n] = x["since"].replace("Z", "+00:00")
    except Exception as e:
        print(f"::warning::NFL news tracker: {e}")


LINEUP_GATE = os.environ.get("LINEUP_GATE", "1") != "0"
_AVAIL = []


def availability():
    """Today's NBA lineups (injuries.Availability) if the feed is fresh, else None (gate skipped)."""
    if not _AVAIL:
        av = None
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import injuries
            a = injuries.Availability()
            upd = datetime.fromisoformat(str(a.updated).replace("Z", "+00:00")) if a.updated else None
            if a.ok and upd and (datetime.now(timezone.utc) - upd).total_seconds() < 3 * 3600:
                av = a
            else:
                print(f"lineup gate off: NBA lineup feed {'stale (' + str(a.updated) + ')' if a.updated else 'missing'}")
        except Exception as e:
            print(f"::warning::lineup gate off: {e}")
        _AVAIL.append(av)
    return _AVAIL[0]


# Injury feeds: the jobs that write them only run part of the day (Sydney hours below, see nba-alerts.yml / nfl-alerts.yml),
# so overnight an older file is normal. "Stale" = it missed FEED_MAX_H of the hours it should have been running.
FEED_MAX_H = float(os.environ.get("FEED_MAX_H", "3"))   # 0 = check off
FEED_WARN_MIN = float(os.environ.get("FEED_WARN_MIN", "15"))
FEEDS = {"basketball_nba": ("NBA", os.environ.get("INJ_STATE", "alerts-state/state.json"), "updated", 6, 16),
         "americanfootball_nfl": ("NFL", os.environ.get("NFL_STATE", "alerts-state/nfl_state.json"), "at", 3, 14)}
FEED_HELD = {}   # {league: reason} for props held on it this run, so main() can warn Jayden


def feed_stale(sk, now=None, start=None):
    """Why this league's injury feed can't be trusted right now, or None."""
    if not FEED_MAX_H or sk not in FEEDS:
        return None
    lg, path, field, opens, shuts = FEEDS[sk]
    d = load(path, {})
    ts = d.get(field) if isinstance(d, dict) else None
    if not ts:
        return f"injury feed missing ({lg})"
    if sk == "basketball_nba" and not d.get("injuries"):   # someone's always hurt: a blank report is a failed download, not good news
        return f"injury feed came back empty ({lg})"
    try:
        upd = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        upd = upd if upd.tzinfo else upd.replace(tzinfo=timezone.utc)
    except ValueError:
        return f"injury feed has no readable time ({lg})"
    now = now or datetime.now(timezone.utc)
    if upd - now > timedelta(minutes=2):   # clocks differ by seconds, not minutes
        return f"injury feed has a time in the future ({lg})"
    syd = now.astimezone(ZoneInfo("Australia/Sydney"))
    due = now   # when it should last have updated
    awake = opens + 1 <= syd.hour < shuts   # +1h: GitHub often starts the first run late
    if not awake and start:   # starts before the feed's back up (e.g. a 4am NBA matinee): no newer news is coming, so its real age counts
        try:
            wake = syd.replace(hour=opens, minute=0, second=0, microsecond=0) + timedelta(days=1 if syd.hour >= shuts else 0, hours=1)
            awake = datetime.fromisoformat(str(start).replace("Z", "+00:00")) < wake
        except ValueError:
            pass
    if not awake:   # asleep: judge it at last shut
        shut = syd.replace(hour=shuts, minute=0, second=0, microsecond=0)
        due = shut if syd >= shut else shut - timedelta(days=1)
    if (due - upd).total_seconds() > FEED_MAX_H * 3600:
        return f"injury feed out of date ({lg}, last updated {upd.astimezone(ZoneInfo('Australia/Melbourne')).strftime('%a %-I:%M%p').lower()})"
    return None


def feed_hold(sk, start=None):
    """feed_stale for one prop, remembered for the warning if the feed's really down (2h+ into its day, not just a late
    first run or a game that starts before the feed does, so nothing buzzes at 4am)."""
    why = feed_stale(sk, start=start)
    if why and FEEDS[sk][3] + 2 <= datetime.now(ZoneInfo("Australia/Sydney")).hour < FEEDS[sk][4]:
        FEED_HELD[FEEDS[sk][0]] = why
    return why


def feed_warning(state, now):
    """Push to Jayden's own channel when props have been held on a dead injury feed for FEED_WARN_MIN minutes (one missed
    download fixes itself on the next run). Once a day per league."""
    for k in [k for k in state if k.startswith("feedbad|") and k.split("|")[1] not in FEED_HELD]:
        del state[k]   # it's back (or nothing's waiting on it): start the clock again next time
    for lg, why in FEED_HELD.items():
        fresh = {"since": now.isoformat(), "edge": 0, "price": 0, "tag": ""}
        bad = state.get(f"feedbad|{lg}")
        try:
            if not timedelta(0) <= now - datetime.fromisoformat(bad["since"]) < timedelta(days=2):
                bad = fresh
        except Exception:   # first time, or a damaged entry: start the clock (a bad one must not silence the warning)
            bad = fresh
        bad["at"] = now.isoformat()
        state[f"feedbad|{lg}"] = bad
        k = f"feedwarn|{lg}|{now.astimezone(ZoneInfo('Australia/Melbourne')).date()}"
        if k in state or not TOPIC or now - datetime.fromisoformat(bad["since"]) < timedelta(minutes=FEED_WARN_MIN):
            continue
        try:
            ok = _push(TOPIC, f"🔧 {lg} props are on hold", [f"{why[0].upper() + why[1:]}. No {lg} prop alerts until it updates again.",
                       f"Check the {lg} alerts job in GitHub Actions."], priority=4)
        except Exception as e:   # timeout, no connection
            print(f"::warning::{lg} feed warning not sent: {type(e).__name__} {e}")
            ok = False
        if not ok:
            print(f"::warning::{lg} props are on hold and the warning push failed, trying again next run")
        else:
            state[k] = {"at": now.isoformat(), "edge": 0, "price": 0, "tag": ""}


def refine(p, form=None, ladder=False):
    """Why this pick can't alert, or None. The injury feed goes last, so only props that would have gone out count as
    held on it (and set off the warning). They come back every run, so they alert once the feed's updating again."""
    lg = p.get("log") or {}
    return _bars(p, form, ladder) or (feed_hold(str(lg.get("sport_key") or ""), p.get("start")) if lg.get("desc") else None)


def _bars(p, form=None, ladder=False):
    """Why this pick misses the tighter bars, or None."""
    lg = p.get("log") or {}
    if not lg:
        return None   # racing
    if lg.get("src") == "news":   # timing is the edge: no early hold, lineup wait or sharp line needed
        sm = steam(p.get("src_item") or {})
        if (sm.get("pct") or 0) <= -DRIFT_PCT:
            return f"news pick but the line's drifting away ({sm['pct']:+.1f}%)"
        return None if p["edge"] >= NEWS_ALERT_MIN else f"news pick under {NEWS_ALERT_MIN:g}%"
    sk = str(lg.get("sport_key") or "")
    if lg.get("desc") and sk in STALE_STATS:   # form off old games isn't form (Dec 2026: NBL logs froze for 2 weeks)
        return f"player stats out of date (last updated {str(STALE_STATS[sk])[:10]})"
    if sk == "basketball_nbl" and not lg.get("desc") and not NBL_GAMES:
        return "NBL game market (losing market)"
    st, rid = review_rule(p)
    if st == "live":   # weekly model review rule Jayden said yes to
        return f"model review {rid} (approved rule)"
    if PROPS_PIN_ONLY and lg.get("desc") and str(lg.get("src") or "").replace("hot-", "") == "fd":
        return "prop priced off FanDuel only (props need Pinnacle)"
    why = clv_rules(p) or mates_rule(p)
    if why:
        return why
    mk = str(lg.get("mk") or "").replace("_alternate", "")
    if not lg.get("desc"):   # game market (H2H / line / total)
        if str(lg.get("sport_key") or "").startswith("soccer"):
            return "soccer game market"
        if lg.get("src") != "pin":
            return "game market without a Pinnacle price"
        if p["edge"] < GAME_MIN and not (steamed(p.get("src_item")) and steam(p.get("src_item")).get("stale")):
            return f"game market under {GAME_MIN:g}% edge"
        return None
    if str(lg.get("sport_key") or "") == "americanfootball_nfl":
        if mk in NFL_BLOCK_ALL or (ladder and mk in NFL_BLOCK):
            return f"NFL {mk.replace('player_', '')}{' ladder' if ladder else ''} (losing market)"
        if str(lg.get("src") or "") not in ("pin", "hot-pin"):   # FanDuel backup not enough for NFL (11/32 since 18 Nov)
            return "NFL prop without a Pinnacle price"
        if p["edge"] < NFL_MIN:
            return f"NFL prop under {NFL_MIN:g}% edge"
    v = p.get("src_item") or {}
    cb = v.get("comeback")
    if lg.get("side") == "Under" and cb:   # Dec 2026: Morant Under 28.5 PRA, 3 games back from a month out
        return f"Under while he's {cb['g']} games back from {cb['out']} days out ({cb['now']:g} {cb.get('what', 'min')} vs {cb['pre']:g} before)"
    if lg.get("side") == "Under" and len(form or []) >= 2 and (form[1] or 0) < UNDER_MIN_GAMES:
        return f"Under on only {form[1]} games of form (needs {UNDER_MIN_GAMES})"
    if lg.get("side") == "Over" and v.get("msrc") not in SHARP_SRC and v.get("mkt") and p.get("price"):
        mkt_edge = (p["price"] * v["mkt"] - 1) * 100
        if mkt_edge < MODEL_OVER_MKT:
            return f"model-priced Over only {mkt_edge:+.1f}% vs market (needs {MODEL_OVER_MKT:g}%)"
    if mk in COMBO and p["edge"] < COMBO_MIN:
        return f"combo prop under {COMBO_MIN:g}% edge"
    if lg.get("side") == "Over" and not ladder and p["edge"] < OVER_MIN:
        ok = form and len(form) >= 2 and (form[1] or 0) >= MIN_FORM_GAMES and form[0] / form[1] >= OVER_FORM
        if not ok:
            return f"main-line Over under {OVER_FORM:.0%} form and {OVER_MIN:g}% edge"
    return None


RACE_MIN = float(os.environ.get("RACE_MIN", "5"))   # racing: % over the market + model blend (betfair_models.racing_value)
MAX_PER_PUSH = 6
MAX_SINGLE = 10**6   # no limit: every new value bet gets its own notification
# Flat staking from 28 Dec 2026: the bigger suggested stakes weren't earning more than 1U on everything (staked ROI 4.9% v
# 5.3% flat over 1,203 bets). FLAT_STAKES=0 brings the old edge-sized (quarter Kelly) stakes back.
FLAT_STAKES = os.environ.get("FLAT_STAKES", "1") != "0"
BASE_UNITS = float(os.environ.get("BASE_UNITS", "1"))      # every alert
MAX_UNITS = float(os.environ.get("MAX_UNITS", "1.5"))      # biggest stake on any alert: Pinnacle-priced sharp moves (3U to 28 Dec)
NFL_UNITS = float(os.environ.get("NFL_UNITS", "0.5"))      # NFL is on probation until 100+ bets have a properly checked close
GAME_CAP = float(os.environ.get("GAME_CAP", "2"))          # most units on one game (0 = off)
# most units on one sport in one day (Melbourne), e.g. "americanfootball_nfl:6,basketball_nba:6". No entry = no cap
SLATE_CAPS = {k.strip(): float(v) for k, _, v in (x.partition(":") for x in
              os.environ.get("SLATE_CAPS", "americanfootball_nfl:6").split(",")) if k.strip() and v}
BANK_UNITS = 100     # old staking: quarter Kelly on a 100-unit bank


GOOD_MATCHUP = ("matchup is on his side", "matchup is on the Under's side", "a good matchup for him", "which suits the Under")
LIKED_VERDICT = ("is one we like", "looks the right side of this line")


def founder_ok(p):
    """Founding members get the props where the write-up says the matchup is good AND the verdict is one we like."""
    secs = {}
    for para in ((p.get("why") or [""])[0] or "").split("\n\n"):
        k = para.split(":", 1)[0]
        for name in ("Matchup", "Verdict"):
            if k.endswith(name):
                secs[name] = para
    return any(x in secs.get("Matchup", "") for x in GOOD_MATCHUP) and any(x in secs.get("Verdict", "") for x in LIKED_VERDICT)


def alert_tier(p):
    """Who gets this alert in the app / Discord: founder (best-backed props) < core (all props) < vip (everything)."""
    prop = bool((p.get("log") or {}).get("desc")) and p.get("emoji") not in ("🏇", "🐕")
    return ("founder" if founder_ok(p) else "core") if prop else "vip"


def one_para(p, lines):
    """The alert as one paragraph for Discord (alert_text.py); the old layout if that fails or it isn't a player prop."""
    try:
        import alert_text
        return alert_text.para(p, lines) or lines
    except Exception as e:
        print(f"::warning::one-paragraph alert failed, old layout used: {type(e).__name__} {e}")
        return lines


def app_push(cat, title, lines, url, min_tier, full=None, thread=None, sent=None):
    """Members' app alerts (web push, scripts/web_push.py), next to the ntfy channels, plus the matching
    Discord channel (scripts/discord_post.py). Discord gets `full` (the whole write-up) when given, since
    push notifications are short. Never fails the caller."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import discord_post
        discord_post.alert(cat, title, full or lines, url, min_tier, thread=thread, sent=sent)
    except Exception as e:
        print(f"::warning::discord post failed: {e}")
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import web_push
        return web_push.send(cat, title, lines, url, min_tier)
    except Exception as e:
        print(f"::warning::app push failed: {e}")
        return 0


def push(title, lines, click=None, actions=()):
    """Send to Jayden's topic and, if set, the VIP members' topic. True if any send worked."""
    ok = False
    for t in dict.fromkeys(x for x in (TOPIC, MEMBER_TOPIC) if x):   # same topic in both secrets = send once
        ok = _push(t, title, lines, click, actions) or ok
    if not TOPIC and not MEMBER_TOPIC:
        print("::warning::NTFY_TOPIC secret is empty - value alerts not sent")
    return ok


def _push(topic, title, lines, click=None, actions=(), priority=4):
    body = "\n".join(lines)
    acts = list(actions)[:2] + [{"action": "view", "label": "Open Discord", "url": DISCORD, "clear": False}]
    msg = {"topic": topic, "title": title, "message": body,   # titles carry their own emoji, so no ntfy tag (it doubled up)
           "priority": priority, "actions": acts}
    if click:
        msg["click"] = click
    req = urllib.request.Request("https://ntfy.sh/", data=json.dumps(msg).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
        print(f"pushed: {title}" + (" (members)" if topic == MEMBER_TOPIC and topic != TOPIC else ""))
        return True
    except urllib.error.HTTPError as e:
        print(f"::error::ntfy {e.code}: {e.read()[:300]!r}")
        return False


def stake(edge_pct, price):
    if price <= 1:
        return 0.5
    k = (edge_pct / 100) / (price - 1)
    return max(0.5, min(3.0, round(BANK_UNITS * k / 4 * 2) / 2))


def review_rule(p):
    """(status, id) from the weekly model review: 'live' = blocked, 'ready' = half stake till Jayden answers."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import model_review
        return model_review.verdict(p)
    except Exception as e:
        print(f"::warning::model review: {e}")
        return None, None


def pstake(p):
    """Stake for an alert: half size (min 0.5U) when the player is questionable or game-time, or when it's the
    second prop on the same side of the same game (two Unders or two Overs in one game win and lose together)."""
    if p.get("u") is not None:   # already settled for this alert (cap_stake), so every message shows the same stake
        return p["u"]
    if FLAT_STAKES:
        lg = p.get("log") or {}
        if lg.get("sport_key") == "americanfootball_nfl":
            return NFL_UNITS
        half = "⚠️" in (p.get("tag") or "") or p.get("corr") or lg.get("src") == "news" or review_rule(p)[0] == "ready"
        if half:
            return max(0.5, BASE_UNITS / 2)
        sharp = str(lg.get("src") or "").replace("hot-", "") == "pin" and steamed(p.get("src_item"))
        return MAX_UNITS if sharp else min(BASE_UNITS, MAX_UNITS)
    u = stake(p["edge"], p["price"]) * bucket_mult(p)
    u = max(0.5, min(MAX_UNITS, round(u * 2) / 2))
    return max(0.5, round(u / 2 * 2) / 2) if "⚠️" in (p.get("tag") or "") or p.get("corr") or review_rule(p)[0] == "ready" else u


def cap_keys(p):
    """[(state key, cap)] a bet's units count towards: its game, and its sport's day. Racing has no caps."""
    lg, out = p.get("log") or {}, []
    if not (lg.get("sport_key") and p.get("start")):
        return out
    if GAME_CAP and (lg.get("ev") or p.get("game")):
        out.append((f"cap|g|{lg.get('ev') or p['game']}", GAME_CAP))
    if SLATE_CAPS.get(lg["sport_key"]):
        day = datetime.fromisoformat(p["start"].replace("Z", "+00:00")).astimezone(ZoneInfo("Australia/Melbourne")).date()
        out.append((f"cap|s|{lg['sport_key']}|{day}", SLATE_CAPS[lg["sport_key"]]))
    return out


def cap_stake(p, state):
    """Stake after the caps: trimmed to the room left, 0 = no room. A bet that already alerted keeps its first stake."""
    old = state.get(p["key"]) or state.get(p.get("ck") or "") or {}
    if old.get("u") and not old.get("held"):
        return old["u"]
    u = pstake(p)
    for k, cap in cap_keys(p):
        u = min(u, cap - (state.get(k) or {}).get("used", 0))
    return u if u >= 0.5 else 0


def book_stake(p, state, now):
    """Count a posted bet's units towards its caps, once per bet."""
    old = state.get(p["key"]) or state.get(p.get("ck") or "") or {}
    if old.get("u") and not old.get("held"):
        return
    for k, _ in cap_keys(p):
        state[k] = {"at": now.isoformat(), "edge": 0, "price": 0, "tag": "", "used": (state.get(k) or {}).get("used", 0) + pstake(p)}


# Record to 13 Dec (912 bets): Unders beat the close 81% (CLV +4.2%), Overs 48% (+0.4%); Pinnacle-priced 75% (+3.4%);
# sharp move alerts 91% (+3.9%). Stakes lean into what's proven. STAKE_BUCKETS=0 turns it off.
STAKE_BUCKETS = os.environ.get("STAKE_BUCKETS", "1") != "0"


def bucket_mult(p):
    lg, v = p.get("log") or {}, p.get("src_item") or {}
    if not STAKE_BUCKETS or not lg:
        return 1.0
    m = 1.0
    if lg.get("desc"):
        m *= 1.25 if lg.get("side") == "Under" else 0.75
    if str(lg.get("src") or "").replace("hot-", "") in SHARP_SRC:   # Pinnacle or FanDuel fair price (FD: 81% beat the close, +3.5% CLV to 20 Dec)
        m *= 1.2
    if steamed(v):
        m *= 1.25
    if lg.get("src") == "news":   # new and unproven: smaller stakes until the record says otherwise
        m *= 0.6
    return m


def bar_for(p):
    """The edge (%) this bet had to clear to alert, so the alert can give a minimum price to take."""
    lg, v = p.get("log") or {}, p.get("src_item") or {}
    if not lg:
        return RACE_MIN
    if steamed(v):
        return min(MIN_VALUE, STEAM_MIN)
    sk = str(lg.get("sport_key") or "")
    bars = [MIN_VALUE]
    if sk in SHARP_EXEMPT and str(lg.get("src") or "").replace("hot-", "") not in SHARP_SRC:
        bars.append(EXEMPT_MIN)
    if sk == "americanfootball_nfl":
        bars.append(NFL_MIN)
    if not lg.get("desc"):
        bars.append(GAME_MIN)
    elif lg.get("side") == "Under":
        bars.append(UNDER_EDGE)
    return max(bars)


def min_price(p):
    """Lowest price still worth taking: the fair price x (1 + the bar). The alert's edge is measured against
    that same fair price, so fair = price / (1 + edge)."""
    fair = p["price"] / (1 + p["edge"] / 100)
    return fair * (1 + bar_for(p) / 100)


def tip(iso):
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(SYD).strftime("%a %-I:%M%p").replace("AM", "am").replace("PM", "pm")
    except Exception:
        return ""


START_BUFFER = timedelta(minutes=float(os.environ.get("START_BUFFER_MIN", "10")))   # no alerts this close to (or after) start


def started(iso, now):
    """True once the game is within START_BUFFER of starting: too late to get on, and the
    scheduled time can be off. Racing uses the same cutoff."""
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")) <= now + START_BUFFER
    except Exception:
        return False


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def tag(x):
    """Availability marker added by fetch_odds (NBA): starting / questionable / game-time / bench."""
    f = x.get("inj") or ""
    bk = x.get("back")
    if bk:   # a big-minutes teammate returning: his recent form came without him
        return f" ⚠️{f + ' ' if f in ('Q', 'GTD') else ''}{bk['n'].split()[-1]} back"
    if f in ("Q", "GTD"):
        return f" ⚠️{f}"
    if f == "Bench":
        return " (bench)"
    return " ✅starting" if x.get("starting") else ""


def emoji(key, title=""):
    k, t = str(key or ""), str(title or "").lower()
    if k.startswith("basketball") or t in ("nba", "nbl"):
        return "🏀"
    if k.startswith("soccer") or any(w in t for w in ("league", "liga", "bundesliga", "serie", "ligue", "cup", "epl", "mls", "nations")):
        return "⚽"
    if k.startswith("americanfootball") or t in ("nfl", "ncaaf"):
        return "🏈"
    if k.startswith(("aussierules", "rugby")) or t in ("afl", "nrl"):
        return "🏉"
    if k.startswith("tennis"):
        return "🎾"
    if k.startswith("cricket"):
        return "🏏"
    if k.startswith("icehockey"):
        return "🏒"
    if k.startswith("baseball"):
        return "⚾"
    return "🎯"


def away_at_home(g, key=""):
    """picks.py writes 'Home v Away'; Hot stats writes 'Away @ Home'. Use one style so a game groups once.
    Tennis and fights have no home side, so they keep 'A v B'."""
    if " v " in g and not str(key or "").startswith(("tennis", "mma")):
        h, a = g.split(" v ", 1)
        return f"{a} @ {h}"
    return g


def _frac(x):
    return f"{x[0]}/{x[1]}" if x and x[1] else None


def analysis(v, side):
    """Short tipster-style case for an NBA/NBL prop: the write-up from hot.json (writeup.py), else quick bullets."""
    if v.get("why"):
        return [v["why"]]
    out, pt, sd = [], v.get("point"), side.lower()
    games = v.get("games") or []
    if games:
        out.append(f"Last 5: {', '.join(str(g[3]) for g in games[:5])}. Averaging {v.get('avg')} on a {pt} line")
    l10, l5 = v.get("l10"), v.get("l5")
    if l10 and l10[1]:
        bit = f"Gone {sd} in {l10[0]} of his last {l10[1]}"
        if l5 and l5[1]:
            bit += f", {l5[0]} of the last {l5[1]}"
        if v.get("vs") and v["vs"][1]:
            bit += f", {v['vs'][0]} of {v['vs'][1]} v {v.get('opp')}"
        out.append(bit)
    if v.get("ctx"):
        out.append(v["ctx"][:1].upper() + v["ctx"][1:])
    if v.get("wo"):
        w = v["wo"]
        last = w["n"].split()[-1]
        out.append(f"{last} out. He's averaging {w['avg']} without him, {w['with']} with")
    pr = sorted((v.get("prices") or {}).items(), key=lambda x: -x[1])
    if len(pr) > 1:
        out.append(f"Best price {pr[0][1]:.2f} {pr[0][0]}, most books {sorted(p for _, p in pr)[len(pr)//2]:.2f}")
    if v.get("inj"):
        out.append(f"He's listed {v['inj']}, make sure he plays")
    return out


def _nm(x):
    return " ".join(re.sub(r"[^a-z0-9 ]", "", str(x or "").lower().replace("-", " ")).split())


def team_map(hot):
    """{player name: team} from Hot stats (NBA + NBL) and the public NBL player list, so alerts can say who he plays for."""
    m = {}
    for p in (load(os.path.join(OUT, "nbl_players.json"), {}) or {}).get("players") or []:
        if p.get("n") and p.get("t"):
            m[_nm(p["n"])] = p["t"]
    for lst in ("items", "value"):
        for v in hot.get(lst) or []:
            if v.get("player") and v.get("team"):
                m[_nm(v["player"])] = v["team"]
    return m


def with_team(sel, teams):
    """'Dash Daniels Over 4.5' -> 'Dash Daniels (Melbourne United) Over 4.5' when we know his team."""
    w = str(sel).split()
    for k in range(min(len(w), 4), 0, -1):
        t = teams.get(_nm(" ".join(w[:k])))
        if t:
            return " ".join(w[:k]) + f" ({t})" + ("" if k == len(w) else " " + " ".join(w[k:]))
    return sel


def same_bet(p):
    """One key per real bet whatever source found it: player, market (main and alt lines together), side, line."""
    lg = p.get("log") or {}
    if not (lg.get("desc") and lg.get("mk") and lg.get("side") and lg.get("point") is not None):
        return None
    return f"bet|{_nm(lg['desc'])}|{str(lg['mk']).replace('_alternate', '')}|{lg['side']}|{float(lg['point']):g}"


SKIPS = []   # (pick, reason) the rules turned down this run: logged so the bet log can grade the passes on CLV too


def collect(now):
    out = []
    hot = load(os.path.join(OUT, "hot.json"), {})
    STALE_STATS.clear()
    STALE_STATS.update(hot.get("stale") or {})
    teams = team_map(hot)
    for v in hot.get("news") or []:   # news edge: teammate just ruled out, books not caught up (hot.py)
        n = v.get("news") or {}
        first = NEWS_SEEN.get(n.get("n"))
        try:
            age = (now - datetime.fromisoformat(first)).total_seconds() / 3600 if first else 99
        except Exception:
            age = 99
        if age > NEWS_FRESH_H or started(v.get("start", ""), now) or (v.get("price") or 0) > MAX_PRICE:
            continue
        if feed_hold(str(v.get("sk") or ""), v.get("start")):
            continue
        if v.get("msrc") in SHARP_SRC:   # a sharp line exists now: the normal path judges it
            continue
        side = "Over"
        last = n["n"].split()[-1]
        add = SITE + "/tracker.html?" + urllib.parse.urlencode({
            "add": 1, "lg": v.get("lg") or "NBA", "player": v["player"], "stat": v["stat"], "side": side,
            "line": v.get("point", ""), "odds": v["price"], "book": v["book"]})
        out.append({"tag": " 📰" + tag(v), "key": f"hot|{v['player']}|{v['stat']}|{v.get('point')}|{side}",
                    "edge": n["value"], "price": v["price"], "start": v.get("start", ""),
                    "text": f"{with_team(v['player'], teams)} 📰{tag(v)} {v['line']} {v['stat']} @ {v['price']:.2f} {v['book']}",
                    "sel": f"{with_team(v['player'], teams)}{tag(v)} {v['line']} {v['stat']}", "book": v["book"],
                    "game": v.get("game", ""), "lg": v.get("lg", ""), "emoji": emoji(v.get("sk"), v.get("lg")),
                    "sub": f"📰 News: {n['n']} out ({age * 60:.0f} min ago). {n['avg']} without him v {n['with']} with, "
                           f"over {n['g']} games. Fair {1 / n['prob']:.2f}, get on before the books move",
                    "why": [f"📰 {last} was just ruled out. {v['player'].split()[-1]} averages {n['avg']} without him "
                            f"({n['with']} with), and the line hasn't moved yet"] + analysis(v, side),
                    "add": add, "src_item": v, "news": n,
                    "log": {"ev": v.get("ev"), "mk": v.get("mk"), "desc": v.get("desc") or v["player"], "side": side,
                            "point": v.get("point"), "sport_key": v.get("sk"), "fair": round(1 / n["prob"], 3),
                            "src": "news"}})
        print(f"news edge: {out[-1]['sel']} +{n['value']:.1f}% ({n['n']} out {age * 60:.0f} min ago)")
    pool = hot.get("value") or []
    if LOOSE:   # founder top-up: any hot prop with Aussie-market value, not just the ones that beat the alert floor
        seen = {(v.get("player"), v.get("stat"), v.get("point")) for v in pool}
        pool = pool + [v for v in hot.get("items") or [] if (v.get("player"), v.get("stat"), v.get("point")) not in seen]
    for v in pool:
        if (v.get("value") or 0) < (LOOSE_MIN if LOOSE else floor(v)) or started(v.get("start", ""), now) or not backed(v.get("l10")) \
                or (v.get("price") or 0) > MAX_PRICE:
            continue
        edge = v["value"]
        if LOOSE:
            # no sharp line needed, but don't top up with a bet Pinnacle/FanDuel clearly price against
            if v.get("msrc") in SHARP_SRC and v.get("mkt") and (v["price"] * v["mkt"] - 1) * 100 < LOOSE_SHARP_MIN:
                continue
        elif SHARP_ONLY and v.get("sk") in SHARP_EXEMPT and v.get("msrc") not in SHARP_SRC:
            if edge < EXEMPT_MIN:
                print(f"skipped (no sharp line, {edge:+.1f}% under {EXEMPT_MIN:g}%): {v['player']} {v['line']} {v['stat']}")
                continue
        elif SHARP_ONLY:
            if v.get("msrc") not in SHARP_SRC or not v.get("mkt"):
                print(f"skipped (no Pinnacle/FanDuel line): {v['player']} {v['line']} {v['stat']}")
                continue
            sharp = round((v["price"] * v["mkt"] - 1) * 100, 1)   # edge v the sharp no-vig chance
            if sharp < floor(v):
                print(f"skipped (only {sharp:+.1f}% v {SHARP_NAME[v['msrc']]}): {v['player']} {v['line']} {v['stat']}")
                continue
            edge = min(edge, sharp)
        side = "Under" if str(v.get("line", "")).lower().startswith("u") else "Over"
        add = SITE + "/tracker.html?" + urllib.parse.urlencode({
            "add": 1, "lg": v.get("lg") or "NBA", "player": v["player"], "stat": v["stat"], "side": side,
            "line": v.get("point", ""), "odds": v["price"], "book": v["book"]})
        out.append({"tag": tag(v), "key": f"hot|{v['player']}|{v['stat']}|{v.get('point')}|{side}",
                    "edge": edge, "price": v["price"], "start": v.get("start", ""),
                    "text": f"{with_team(v['player'], teams)}{tag(v)} {v['line']} {v['stat']} @ {v['price']:.2f} {v['book']}",
                    "sel": f"{with_team(v['player'], teams)}{tag(v)} {v['line']} {v['stat']}", "book": v["book"],
                    "game": v.get("game", ""), "lg": v.get("lg", ""), "emoji": emoji(v.get("sk"), v.get("lg")),
                    "sub": (f"fair {1 / v['mkt']:.2f} ({SHARP_NAME[v['msrc']]})" if SHARP_ONLY and v.get("msrc") in SHARP_NAME
                            else f"fair {1 / v['prob']:.2f} (Aussie market + form)" if v.get("prob") else ""),
                    "why": analysis(v, side),
                    "add": add, "src_item": v,   # devil's advocate reads the model's numbers off this
                    "log": {"ev": v.get("ev"), "mk": v.get("mk"), "desc": v.get("desc") or v["player"], "side": side,
                            "point": v.get("point"), "sport_key": v.get("sk"), "fair": round(1 / v["prob"], 3) if v.get("prob") else None,
                            "src": "hot-" + str(v.get("msrc") or "")}})
        why_not = refine(out[-1], v.get("l10"), str(v.get("line", "")).endswith("+") or "_alternate" in str(v.get("mk")))
        if why_not:
            SKIPS.append((out[-1], why_not))
            print(f"skipped ({why_not}): {out.pop()['sel']}")
    key = os.environ.get("ODDS_ALERTS_KEY", "").strip()
    bundle = load(os.path.join(OUT, "picks.json"), None)
    if key and bundle and bundle.get("ct"):
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import picks
        try:
            summ = picks.decrypt_with_key(bundle, key)
        except Exception as e:
            print(f"::warning::couldn't read picks.json: {e}")
            summ = {}
        for o in summ.get("overlays") or []:
            if o["edge_pct"] < floor(o) or started(o.get("start", ""), now) or o["price"] > MAX_PRICE:
                continue
            if SHARP_ONLY and o.get("fair_src") not in SHARP_SRC:
                if o.get("sport_key") not in SHARP_EXEMPT or o["edge_pct"] < EXEMPT_MIN:
                    print(f"skipped (no Pinnacle/FanDuel line): {o['pick']}")
                    continue
            if o.get("model") and not o["model"].get("agree"):
                print(f"skipped (Betfair's model disagrees): {o['pick']}")
                continue
            if not backed(o.get("form")):
                print(f"skipped (stats don't back it, {o['form'][0]}/{o['form'][1]}): {o['pick']}")
                continue
            fm = o.get("form")
            if o.get("desc") and not (fm and len(fm) >= 2 and (fm[1] or 0) >= MIN_FORM_GAMES):
                print(f"skipped (player prop with no stats logged): {o['pick']}")   # price alone isn't enough
                continue
            out.append({"tag": tag(o), "key": f"ov|{o['game']}|{o['market']}|{o['pick']}",
                        "edge": o["edge_pct"], "price": o["price"], "start": o.get("start", ""),
                        "text": f"{with_team(o['pick'], teams)}{tag(o)} ({o['market']}) @ {o['price']:.2f} {o['book']}",
                        "sel": f"{with_team(o['pick'], teams)}{tag(o)} ({o['market']})", "book": o["book"],
                        "game": away_at_home(o["game"], o.get("sport_key")), "lg": o.get("sport", ""),
                        "emoji": emoji(o.get("sport_key"), o.get("sport")),
                        "sub": f"fair {o['fair']:.2f}",
                        "why": [o["why"]] if o.get("why") else [],
                        "add": None, "src_item": o,
                        "log": {"ev": o.get("ev"), "mk": o.get("mk"), "desc": o.get("desc") or "", "side": o.get("side"),
                                "point": o.get("point"), "sport_key": o.get("sport_key"), "fair": o.get("fair"),
                                "src": o.get("fair_src")}})
            why_not = refine(out[-1], o.get("form"), "_alternate" in str(o.get("mk")))
            if why_not:
                SKIPS.append((out[-1], why_not))
                print(f"skipped ({why_not}): {out.pop()['sel']}")
        for o in summ.get("racing_value") or []:   # Betfair back price over the Hub model's rated price
            if started(o.get("start", ""), now):
                continue
            out.append({"tag": "", "key": f"race|{o['game']}|{o['pick']}", "edge": o["edge_pct"], "price": o["price"],
                        "start": o.get("start", ""), "text": f"{o['pick']} (Win) @ {o['price']:.2f} Betfair",
                        "sel": f"{o['pick']} (Win)", "book": "Betfair", "game": o["game"], "lg": o.get("sport", ""),
                        "emoji": "🏇" if o.get("sport") == "Racing" else "🐕", "sub": f"fair {o['fair']:.2f} (model + market)" + (f", rated {o['rated']:.2f}" if o.get('rated') else ""),
                        "why": [o["why"]], "add": None, "log": None})
    return out


ARB_MIN = float(os.environ.get("ARB_MIN", "2.0"))   # % profit needed to alert an arb (~1% vanishes on a thin lay market)
BEST_ARB = None
ARB_BOOKIE = os.environ.get("ARB_BOOKIE", "0") == "1"   # bookie v bookie arb alerts (off: Betfair back/lay only)


def collect_arbs(now):
    """Arbs from picks.json: bookie v bookie (stakes for $100 total) and bookie v Betfair (back $100)."""
    key = os.environ.get("ODDS_ALERTS_KEY", "").strip()
    bundle = load(os.path.join(OUT, "picks.json"), None)
    if not (key and bundle and bundle.get("ct")):
        return []
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import picks
    try:
        summ = picks.decrypt_with_key(bundle, key)
    except Exception as e:
        print(f"::warning::couldn't read picks.json: {e}")
        return []
    print("arbs seen: bookie v bookie " + ", ".join(f"{a['margin_pct']}%" for a in summ.get("arbs") or []) +
          " | back/lay " + ", ".join(f"{a['margin_pct']}%" for a in summ.get("layarbs") or []))
    global BEST_ARB
    BEST_ARB = max([a["margin_pct"] for a in (summ.get("layarbs") or []) + (summ.get("arbs") or [] if ARB_BOOKIE else [])], default=None)
    out = []
    for a in (summ.get("arbs") or []) if ARB_BOOKIE else []:
        if a["margin_pct"] < ARB_MIN or started(a.get("start", ""), now):
            continue
        inv = sum(1 / l["price"] for l in a["legs"])
        lines = [f"${100 / l['price'] / inv:.2f} on {l['pick']} @ {l['price']:.2f} {l['book']}" for l in a["legs"]]
        out.append({"key": "arb|" + a["game"] + "|" + a["market"] + "|" + "|".join(sorted(l["pick"] for l in a["legs"])),
                    "margin": a["margin_pct"], "start": a.get("start", ""), "game": away_at_home(a["game"], a.get("sport_key")),
                    "lg": a.get("sport", ""), "emoji": emoji(a.get("sport_key"), a.get("sport")), "market": a["market"],
                    "title": f"⚖️ Arb +{a['margin_pct']:.1f}% · {a['market']}",
                    "lines": lines + [f"= ${100 / inv - 100:.2f} profit on $100 whatever happens"]})
    for a in summ.get("layarbs") or []:
        if a["margin_pct"] < ARB_MIN or started(a.get("start", ""), now):
            continue
        c, B, L = a["comm_pct"] / 100, a["back"], a["lay"]
        ls = 100 * B / (L - c)
        out.append({"key": f"lay|{a['game']}|{a['market']}|{a['pick']}|{a['book']}",
                    "margin": a["margin_pct"], "start": a.get("start", ""), "game": away_at_home(a["game"], a.get("sport_key")),
                    "lg": a.get("sport", ""), "emoji": emoji(a.get("sport_key"), a.get("sport")), "market": a["market"],
                    "title": f"⚖️ Back/lay arb +{a['margin_pct']:.1f}% · {a['pick']}",
                    "lines": [f"Back $100 on {a['pick']} @ {B:.2f} {a['book']}",
                              f"Lay ${ls:.2f} @ {L:.2f} on Betfair (liability ${ls * (L - 1):.2f})",
                              f"= ${a['margin_pct']:.2f} profit whatever happens, after {a['comm_pct']:g}% Betfair commission"]})
    return sorted(out, key=lambda x: -x["margin"])


def send_arbs(state, now):
    arbs, sent = collect_arbs(now), 0
    for a in arbs:
        old = state.get(a["key"])
        if old and a["margin"] < old["edge"] + 1:
            continue
        lg = f" ({a['lg']})" if a.get("lg") else ""
        lines = [f"{a['emoji']} {a['game']}{lg} · {tip(a['start'])} · {a['market']}"] + a["lines"] + \
                ["Prices move fast: check every leg is still there before betting."]
        app_push("arbs", a["title"], lines[:4], SITE + "/odds.html", "vip")
        if push(a["title"], lines, click=SITE + "/odds.html",
                actions=[{"action": "view", "label": "Odds tracker", "url": SITE + "/odds.html", "clear": False}]):
            state[a["key"]] = {"edge": a["margin"], "price": 0, "tag": "", "at": now.isoformat()}
            sent += 1
    print(f"arb alerts: {len(arbs)} at {ARB_MIN}%+, {sent} sent")
    return sent


RACE_AM_HOUR = int(os.environ.get("RACE_AM_HOUR", "9"))   # Sydney time
RACE_FORM_TRIES = int(os.environ.get("RACE_FORM_TRIES", "4"))   # runs to wait for Gemini's BACK/PASS before posting without
BOTD_HOUR = int(os.environ.get("BOTD_HOUR", "8"))         # Melbourne time: pick the bet of the day from 8am
MEL = ZoneInfo("Australia/Melbourne")


def repeat_note(p, state):
    """The bet of the day / founder top-up often re-posts a bet that already alerted: say so, so nobody doubles up."""
    old = state.get(p["key"]) or (state.get(same_bet(p)) if same_bet(p) else None)
    if not old or not old.get("price"):
        return ""
    return (f"\n🔁 ALREADY ALERTED at ${old['price']:.2f}. Don't place it again"
            + (f" (top up only if your stake isn't full: it's {p['price'] - old['price']:+.2f} better now)." if p["price"] > old["price"] else "."))


def bet_of_day(now, state):
    """One free pick a day: the best value bet starting in the next 20 hours that its stats (props) or Betfair's
    model (game bets) back, at a sensible price. Locked once picked, logged so it's graded like every alert,
    published as botd.json for the home page and pushed to every member + Jayden."""
    mel = now.astimezone(MEL)
    day = mel.date().isoformat()
    b = state.get("botd") or {}
    hist = b.get("hist") or []
    # results for past picks, from the public Tracker record the bet log writes
    rec = load(os.path.join(OUT, "record.json"), {}) or {}
    done = {(r.get("sel"), str(r.get("start"))[:16]): r.get("result") for r in rec.get("recent") or []}
    for h in hist:
        if not h.get("result"):
            h["result"] = done.get((h.get("sel"), str(h.get("start"))[:16]))
    if b.get("date") != day and mel.hour >= BOTD_HOUR:
        cands = []
        for p in collect(now):
            if not p.get("log") or not p.get("start") or not (1.55 <= p["price"] <= 3.2) or p["edge"] < 3:
                continue
            st = state.get(p["key"]) or state.get(same_bet(p) or "") or {}
            if st.get("silent") or (CLAUDE_BACK_ONLY and st.get("cv") != "back"):   # the AIs passed, or Claude hasn't backed it
                continue
            try:
                mins = (datetime.fromisoformat(p["start"].replace("Z", "+00:00")) - now).total_seconds() / 60
            except ValueError:
                continue
            if 45 <= mins <= 20 * 60:
                cands.append(p)
        # props with a full write-up first (stats already back them), then the biggest edge
        cands.sort(key=lambda p: (bool((p["log"] or {}).get("desc")) and bool(p.get("why")), p["edge"]), reverse=True)
        if cands:
            p = cands[0]
            p["u"] = (state.get(p["key"]) or state.get(same_bet(p) or "") or {}).get("u")   # same stake it alerted at
            pick = {"date": day, "sel": p["sel"], "game": p.get("game", ""), "lg": p.get("lg", ""), "start": p["start"],
                    "price": p["price"], "book": p["book"], "edge": p["edge"], "emoji": p["emoji"],
                    "why": (p.get("why") or [""])[0], "add": p.get("add")}
            hist = ([{k: pick[k] for k in ("date", "sel", "game", "lg", "start", "price", "book")}] + hist)[:30]
            b = {"at": now.isoformat(), "date": day, "pick": pick, "hist": hist}
            state["botd"] = b
            title = f"⭐ Bet of the day · {p['sel']}"
            lines = [f"{p['emoji']} {p['game']}{' (' + p['lg'] + ')' if p.get('lg') else ''} · {tip(p['start'])}",
                     f"${p['price']:.2f} at {p['book']} · min ${min_price(p):.2f}" + repeat_note(p, state)]
            why = pick["why"]
            try:
                _push(TOPIC, title, lines + ([why] if why else []), click=SITE + "/#botd")
            except Exception as e:
                print(f"::warning::bet of the day ntfy failed: {e}")
            app_push("botd", title, lines + [x for x in why.split("\n\n") if x.startswith(("📈", "✅", "🤖"))][:2],
                     SITE + "/#botd", "founder", sent=(posted := []))
            try:
                import live_prices
                live_prices.add(p, posted)
            except Exception as e:
                print(f"::warning::live prices (bet of the day): {e}")
            try:   # graded by the bet log like every alert
                old = load(os.path.join(OUT, "new_alerts.json"), [])
                row = {**p["log"], "id": p["key"] + "|" + p["start"], "price": p["price"], "book": p["book"], "edge": p["edge"],
                       "stake": pstake(p), "sel": p["sel"], "game": p.get("game", ""), "lg": p.get("lg", ""),
                       "start": p["start"]}
                with open(os.path.join(OUT, "new_alerts.json"), "w") as f:
                    json.dump(old + [row], f)
            except Exception as e:
                print(f"::warning::couldn't log the bet of the day: {e}")
            print(f"bet of the day: {p['sel']} @ {p['price']}")
    elif b:
        b["hist"] = hist
        b["at"] = now.isoformat()   # keep it in the state file
    # public file for the home page: today's pick (once it's picked) + the record of past picks
    w = sum(1 for h in hist if h.get("result") == "win")
    l = sum(1 for h in hist if h.get("result") == "loss")
    pub = {"updated": now.isoformat(), "today": (b.get("pick") if b.get("date") == day else None),
           "record": [w, l], "hist": hist[:14]}
    with open(os.path.join(OUT, "botd.json"), "w") as f:
        json.dump(pub, f, separators=(",", ":"))


RACE_VERDICT = {"back": "✅ BACK", "pass": "❌ PASS"}


def race_form(items, syd):
    """{runner name (lower): {"note": one-line form note, "verdict": "back"|"pass"|"", "why": short reason}} for the
    morning picks, from one Google-search-grounded Gemini call (only what the form guides it finds say).
    {} without a key or if it fails."""
    try:
        import gemini
        if not gemini.enabled() or not items:
            return {}
        runs = [{"runner": x["name"], "kind": x["kind"], "track": x["venue"], "race": x.get("num"), "box_or_no": x.get("no"),
                 "model_rated_price": x.get("rated"), "next_best": f"{x.get('next')} (${x.get('next_rated', 0):.2f})"}
                for x in items]
        ask = lambda: gemini.ask(
            f"Today is {syd.strftime('%A %-d %B %Y')} in Australia. These are a ratings model's top picks in today's races, "
            "each with the model's rated price. For each runner, search the latest form guides and race news and:\n"
            "1) write ONE short line (max 20 words) on its recent form: last few starts, track/distance record, anything "
            "notable like a class drop, a gear change or a wide barrier/box;\n"
            "2) make the call a sharp punter would: \"back\" if you'd take a price at or above the rated one, \"pass\" if "
            "the form gives a real reason against (bad barrier/box, poor map, fitness, class rise, scratchings). Don't pass "
            "everything. Always give a verdict for every runner you have form for, plus a short reason (max 12 words).\n"
            "Only state what a source says; if you can't find this runner's form, leave it out. Plain Aussie punter "
            "language, no emojis.\n"
            "Reply as JSON only: {\"notes\": [{\"runner\": name exactly as given, \"note\": the form line, "
            "\"verdict\": \"back\"|\"pass\", \"why\": the short reason}]}\n\n"
            + json.dumps(runs), json_out=True, search=True, max_tokens=2000, timeout=120, label="racing form")
        out = ask() or ask()   # a search over 8+ runners can run long: one retry before giving up
        res = {}
        for n in (out or {}).get("notes") or []:
            note = str(n.get("note", "")).strip()
            if not (n.get("runner") and note):
                continue
            v = str(n.get("verdict", "")).strip().lower()
            res[str(n["runner"]).lower()] = {"note": note, "verdict": v if v in RACE_VERDICT else "",
                                             "why": str(n.get("why", "")).strip()}
        return res
    except Exception as e:
        print(f"::warning::racing form notes: {e}")
        return {}


def race_morning(now, state):
    """Once a race day, from 9am Sydney: the Betfair models' standout picks (top-rated runner well clear of
    the next best), so there's a racing push even without live Betfair prices."""
    syd = now.astimezone(SYD)
    if syd.hour < RACE_AM_HOUR or syd.hour >= 18:
        return
    key = os.environ.get("ODDS_ALERTS_KEY", "").strip()
    bundle = load(os.path.join(OUT, "picks.json"), None)
    if not (key and bundle and bundle.get("ct")):
        return
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import picks
    tops = (picks.decrypt_with_key(bundle, key) or {}).get("race_tops") or {}
    day = syd.date().isoformat()
    if tops.get("date") != day or not tops.get("items") or (state.get("race_am") or {}).get("date") == day:
        return
    form = race_form(tops["items"], syd)
    if not form:   # Gemini failed (timeout etc.): hold the post and try again next run, up to RACE_FORM_TRIES runs
        import gemini
        tries = state.get("race_am_try") or {}
        n = tries.get("n", 0) + 1 if tries.get("date") == day else 1
        state["race_am_try"] = {"date": day, "n": n}
        if gemini.enabled() and n < RACE_FORM_TRIES and syd.hour < RACE_AM_HOUR + 3:
            print(f"racing morning: no Gemini verdicts ({gemini.last_error or 'no reply'}), holding the post (try {n})")
            return
    lines, dlines, held = [], [], []   # lines: Jayden's push (everything); dlines: Discord + members' app
    for kind, emo in (("Horse", "🏇"), ("Greyhound", "🐕")):
        xs = [x for x in tops["items"] if x["kind"] == kind]
        if not xs:
            continue
        hdr, keep = ["", f"{emo} {'Horses' if kind == 'Horse' else 'Greyhounds'}"], []
        lines += hdr
        for x in xs:
            row = [f"{x['venue']} R{x['num']}: {(str(x['no']) + '. ') if x.get('no') else ''}{x['name']} rated ${x['rated']:.2f} "
                   f"(next best {x['next']} ${x['next_rated']:.2f})"]
            fm = form.get(x["name"].lower())
            if fm:
                row.append(f"   ↳ {fm['note']}")
                if fm["verdict"]:
                    row.append(f"   ↳ {RACE_VERDICT[fm['verdict']]}" + (f" · {fm['why']}" if fm["why"] else ""))
            lines += row
            if fm and fm["verdict"] == "pass":   # Gemini doesn't like it: not posted to Discord / the app
                held.append(x["name"])
            else:
                keep += row
        if keep:
            dlines += hdr + keep
    foot = ["", "Rated prices from Betfair's data scientists' models, set before the market formed. Ratings go stale fast: "
                "only back one at 5%+ over its rated price at live odds, and never off the rating alone."]
    if form:
        foot.append("Form notes and BACK/PASS calls: Gemini's read of a Google search, so double-check the form guide.")
    title = f"🏇 Model's top picks · {syd.strftime('%a %-d %b')}"
    _push(TOPIC, title, lines[1:] + foot + ([f"🙈 Held from Discord (Gemini PASS): {', '.join(held)}"] if held else []),
          click=SITE + "/odds.html", priority=3)
    if dlines:
        dlines += foot
        app_push("racing", title, [l for l in dlines[1:] if l and not l.startswith("   ↳")][:6], SITE + "/odds.html", "founder",
                 full=[l for l in dlines[1:] if l])   # free for every member
    state["race_am"] = {"at": now.isoformat(), "date": day, "held": held,
                        "gems": {x["name"]: fm["verdict"] for x in tops["items"]
                                 for fm in [form.get(x["name"].lower())] if fm and fm["verdict"]}}
    if held:
        print(f"racing morning: held from Discord (Gemini PASS): {', '.join(held)}")
    print(f"racing morning push: {len(tops['items'])} picks")


LOOSE = False   # set only while the founder top-up gathers candidates
LOOSE_MIN = float(os.environ.get("FOUNDER_LOOSE_MIN", "2"))          # top-up: min % value v the Aussie market
LOOSE_SHARP_MIN = float(os.environ.get("FOUNDER_LOOSE_SHARP", "-3"))  # top-up: skip if this far below the sharp line
FOUNDER_MIN = int(os.environ.get("FOUNDER_MIN", "0"))            # top founders up to this many props a day (0 = off, Dec 2026: quality over quantity)
FOUNDER_FLOOR_HOUR = int(os.environ.get("FOUNDER_FLOOR_HOUR", "7"))   # Melbourne: top up from 10am if short


def founder_day(state, now):
    """Today's (Melbourne) founder-pick count, kept in the state file."""
    day = now.astimezone(MEL).date().isoformat()
    f = state.get("founder_day") or {}
    if f.get("date") != day:
        f = {"date": day, "n": 0, "keys": []}
    f["at"] = now.isoformat()
    state["founder_day"] = f
    return f


def founder_floor(now, state, mute):
    """If fewer than FOUNDER_MIN props have gone to founders today by FOUNDER_FLOOR_HOUR, send the day's best
    remaining props to #founder-picks so the channel is never empty. Best = the write-up's lean first
    (liked verdict, good matchup, any lean), then edge. Logged as founder picks so the tracker counts them."""
    f = founder_day(state, now)
    if f["n"] >= FOUNDER_MIN or now.astimezone(MEL).hour < FOUNDER_FLOOR_HOUR:
        return
    cands = []
    global LOOSE
    LOOSE = True   # the floor exists for days the strict filters find nothing, so it can't reuse them (13 Dec: 0/2 all morning)
    try:
        pool = collect(now)
    finally:
        LOOSE = False
    for p in pool:
        lg = p.get("log") or {}
        if not lg.get("desc") or p.get("emoji") in ("🏇", "🐕") or not p.get("start") or not (1.5 <= p["price"] <= 3.5):
            continue
        if (state.get(p["key"]) or state.get(same_bet(p) or "") or {}).get("silent"):   # both AIs said PASS
            continue
        if p["key"] in f["keys"] or founder_ok(p):   # a founder_ok bet goes out through the normal alert
            continue
        if mute and lg.get("sport_key"):
            import bet_log
            b = {"lg": p.get("lg"), "sport_key": lg["sport_key"], "desc": lg["desc"], "mk": lg.get("mk")}
            if bet_log.bucket(b) in mute or bet_log.mbucket(b) in mute:
                continue
        try:
            mins = (datetime.fromisoformat(p["start"].replace("Z", "+00:00")) - now).total_seconds() / 60
        except ValueError:
            continue
        if not 30 <= mins <= 20 * 60:
            continue
        w = (p.get("why") or [""])[0]
        lean = (any(x in w for x in LIKED_VERDICT), any(x in w for x in GOOD_MATCHUP), "On balance it leans" in w)
        if "doesn't back it up" in w or "enough warning signs" in w:
            continue
        cands.append((lean, p["edge"], p))
    cands.sort(key=lambda c: (c[0], c[1]), reverse=True)
    rows = []
    for _, _, p in cands[:FOUNDER_MIN - f["n"]]:
        title = f"🔒 Founder pick · +{p['edge']:.1f}% · {p['sel']}"
        lines = [f"{p['emoji']} {p['game']}{' (' + p['lg'] + ')' if p.get('lg') else ''} · {tip(p['start'])}",
                 f"${p['price']:.2f} at {p['book']} · {pstake(p):g}U · {p['sub']} · min ${min_price(p):.2f}" + repeat_note(p, state)] + \
                [w for w in (p.get("why") or [""])[0].split("\n\n") if w.strip()]
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import discord_post
            msg = discord_post.send("founder-picks", title, one_para(p, lines), p.get("add") or SITE + "/odds.html")
            if not msg:
                continue
        except Exception as e:
            print(f"::warning::founder top-up post failed: {e}")
            continue
        try:   # live prices panel on the top-up too (Dec 2026: these went out with no panel)
            import live_prices
            live_prices.add(p, [msg] if isinstance(msg, dict) else [])
        except Exception as e:
            print(f"::warning::live prices (founder top-up): {e}")
        f["n"] += 1
        f["keys"].append(p["key"])
        rows.append({**p["log"], "id": p["key"] + "|" + p["start"], "price": p["price"], "book": p["book"], "edge": p["edge"],
                     "stake": pstake(p), "sel": p["sel"], "game": p.get("game", ""), "lg": p.get("lg", ""),
                     "start": p["start"], "tier": "founder"})
        print(f"founder top-up: {p['sel']} (+{p['edge']:.1f}%)")
    if rows:
        try:   # graded by the bet log; an already-logged bet just gets upgraded to a founder pick
            old = load(os.path.join(OUT, "new_alerts.json"), [])
            with open(os.path.join(OUT, "new_alerts.json"), "w") as fh:
                json.dump(old + rows, fh)
        except Exception as e:
            print(f"::warning::couldn't log the founder top-up: {e}")
    elif f["n"] < FOUNDER_MIN:
        print(f"founder top-up: {f['n']}/{FOUNDER_MIN} today, nothing suitable yet")


def main():
    now = datetime.now(timezone.utc)
    if os.environ.get("TEST") == "1":
        push("Value alerts are on ✅", ["You'll get a push the moment an odds update finds a new value bet."])
        return
    state_path = os.path.join(OUT, "alerted.json")
    state = load(state_path, {})
    if not isinstance(state, dict) or not all(isinstance(v, dict) for v in state.values()):   # damaged file: keep what's readable
        print("::warning::alerted.json is damaged, dropping the unreadable entries")
        state = {k: v for k, v in state.items() if isinstance(v, dict)} if isinstance(state, dict) else {}
    # forget anything older than 2 days
    cutoff = (now - timedelta(days=2)).isoformat()
    state = {k: v for k, v in state.items() if str(v.get("at") or "") >= cutoff}
    try:   # Gemini extras (devil's advocate, news check, racing form) share a daily cap under the free tier
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import gemini
        gemini.use_budget(state, GEMINI_PER_DAY)
    except Exception as e:
        print(f"::warning::gemini budget: {e}")
    try:   # Claude's side of the debate: its own daily cap
        import claude_ai
        claude_ai.use_budget(state, CLAUDE_PER_DAY)
    except Exception as e:
        print(f"::warning::claude budget: {e}")

    try:   # league + market types the bet log found don't beat the closing price
        import bet_log
        mute = bet_log.muted()
    except Exception as e:
        print(f"::warning::couldn't read mutes: {e}")
        mute = set()
    try:
        race_morning(now, state)
    except Exception as e:
        print(f"::warning::racing morning push failed: {e}")
    news_track(state, now)
    new, seen = [], set()
    for p in sorted(collect(now), key=lambda x: (not steamed(x.get("src_item")), -x["edge"])):   # sharp moves first: they go stale fastest
        # the same bet can come from two sources (Hot stats value + the odds overlays) under different names
        # ("8+ Pts + Reb" vs "Over 7.5 (Points Rebounds)"): one identity for both, best edge wins
        ck = same_bet(p)
        if ck:
            if ck in seen:
                continue
            seen.add(ck)
        if mute and (p.get("log") or {}).get("sport_key"):
            b = {"lg": p.get("lg"), "sport_key": p["log"]["sport_key"], "desc": p["log"]["desc"], "mk": p["log"].get("mk")}
            if bet_log.bucket(b) in mute or bet_log.mbucket(b) in mute:
                print(f"skipped (muted market): {p['sel']}")
                continue
        old = state.get(p["key"]) or (state.get(ck) if ck else None)
        cleared = "⚠️" in old.get("tag", "") if old else False   # was questionable, now isn't
        if old and p["edge"] < old["edge"] + 3 and p["price"] < old["price"] + REALERT_PRICE and not (cleared and "⚠️" not in p["tag"]):
            continue
        p["again"] = bool(old) and not old.get("silent")   # never sent before = not a "better price"
        p["ck"] = ck
        lgx = p.get("log") or {}
        if lgx.get("desc") and lgx.get("side") in ("Over", "Under") and p.get("game") and p.get("start"):
            gk = f"gs|{p['game']}|{p['start'][:16]}|{lgx['side']}"
            p["gk"] = gk
            p["corr"] = gk in state or any(q.get("gk") == gk for q in new)
        new.append(p)
    if not new:
        print("value alerts: nothing new")
    else:
        # one notification per bet, so each has its own Open Discord and Log bet buttons
        top = new[:MAX_SINGLE]
        sent = []
        for p in top:
            if p.get("start") and started(p["start"], datetime.now(timezone.utc)):   # sending takes a while: check the clock again
                print(f"skipped (starting): {p['sel']}")
                continue
            p["u"] = cap_stake(p, state)
            if not p["u"]:   # its game or day is already full: not posted, but logged as held so it still gets graded
                p["u"] = None
                p["held"] = p["silent"] = p["capped"] = True
                print(f"capped (enough units on this game or day): {p['sel']}")
                sent.append(p)
                continue
            lg = f" ({p['lg']})" if p.get("lg") else ""
            sm = steam(p.get("src_item")) if steamed(p.get("src_item")) else {}
            title = ("⬆️ Better price · " if p.get("again") else "⚡ Sharp move · " if sm else "💰 ") + f"+{p['edge']:.1f}% · {p['sel']}"
            shown = datetime.now(MEL).strftime("%-I:%M%p").lower()
            lines = [f"{p['emoji']} {p['game']}{lg} · {tip(p['start'])}",
                     f"${p['price']:.2f} at {p['book']} at {shown} · {pstake(p):g}U · {p['sub']} · min ${min_price(p):.2f}"
                     + (" · ½ stake (same-game " + (p.get("log") or {}).get("side", "") + ")" if p.get("corr") and pstake(p) < BASE_UNITS
                        and (p.get("log") or {}).get("sport_key") != "americanfootball_nfl" else "")
                     + (f"\n⚡ The sharp price came in from ${sm['from']:.2f} in the last few hours"
                        + (f" and {p['book']} hasn't moved yet. Get on before it does." if sm.get("stale") else ".")
                        if sm else "")] + p.get("why", [])
            acts = [{"action": "view", "label": "Log bet", "url": p["add"], "clear": False}] if p["add"] else []
            acts.append({"action": "view", "label": "Odds tracker", "url": SITE + "/odds.html", "clear": False})
            if p["key"].startswith("race|"):   # Gemini reads the form guide for racing alerts: BACK / PASS (flag only)
                try:
                    import devils_advocate as da
                    rd = da.race(p)
                    if rd:
                        p["gem"] = rd
                        print(f"racing read (Gemini): {rd['verdict']} for {p['sel']}")
                        lines[1] += f"\n🤖 Gemini: {da.VERDICT[rd['verdict']]}" + (f" · {rd['why']}" if rd.get("why") else "")
                        lines += [f"• {t}" for t in rd["points"]]
                        if rd.get("sources"):
                            lines.append("Form: " + " · ".join(u for _, u in rd["sources"]))
                except Exception as e:
                    print(f"::warning::racing read failed: {e}")
            # devil's advocate first (news check + Gemini's BACK/PASS go on the alert itself, incl. Jayden's push)
            th = None
            if p.get("log") and p["key"].startswith(("hot|", "ov|")):   # devil's advocate: the case against, as a thread
                try:
                    import devils_advocate as da
                    bk = None
                    if (p["log"] or {}).get("sport_key"):
                        import bet_log
                        bk = bet_log.bucket({"lg": p.get("lg"), "sport_key": p["log"]["sport_key"], "desc": p["log"].get("desc")}).replace("|", " ")
                    p["da"] = da.case(p, load(os.path.join(OUT, "record.json"), {}), bk)
                    # late news: founder picks, big stakes, and every Under (an Under dies to news that lifts his
                    # minutes, e.g. a limit coming off after an injury, which the box scores can't see yet)
                    if p["log"].get("desc") and (alert_tier(p) == "founder" or pstake(p) >= NEWS_MIN_UNITS
                                                 or p["log"].get("side") == "Under"):
                        nw = da.news(p)   # late news: a live Google search for scratches / minutes limits
                        if nw:
                            p["da"]["news"] = nw
                            print(f"news check: {nw['status']} for {p['sel']}")
                            if nw["status"] in ("out", "warning") and nw["points"]:
                                lines[1] += "\n" + ("🚫 " if nw["status"] == "out" else "⚠️ ") + "Late news: " + nw["points"][0] \
                                            + " Check before betting."   # on line 2 so the short app alert shows it too
                    ai = da.gemini(p, p["da"])   # after the news check, so its call can weigh the news
                    if ai:
                        p["da"]["ai"] = ai
                        print(f"devil's advocate (Gemini): {ai['level']}, {ai.get('verdict')} vs {p['sel']}")
                        if ai.get("verdict"):   # BACK / PASS on the alert itself (flag only, the alert still goes)
                            lines[1] += f"\n🤖 Gemini: {da.VERDICT[ai['verdict']]}" + (f" · {ai['why']}" if ai.get("why") else "")
                        try:   # Claude argues with Gemini's call, Gemini gets a reply (flag only, graded on the bet log)
                            db = da.debate(p, p["da"])
                            if db:
                                p["da"]["debate"] = db
                                print(f"debate: Claude {db['claude']['verdict']}, final {db['final']} vs {p['sel']}"
                                      f" | why: {db['claude'].get('why')} | points: {db['claude'].get('points')}"
                                      f" | Gemini reply: {(db.get('reply') or {}).get('text')}")
                                cl, rp = db["claude"], db.get("reply") or {}
                                lines[1] += f"\n🧠 Claude: {da.VERDICT[cl['verdict']]}" + (f" · {cl['why']}" if cl.get("why") else "")
                                # say when Gemini flipped after Claude's reply, or "Both say PASS" under a Gemini BACK reads wrong
                                flip = rp.get("verdict") and rp["verdict"] != ai["verdict"]
                                lines[1] += f"\n⚖️ {da.FINAL[db['final']]}" + (f" (Gemini changed to {rp['verdict'].upper()})" if flip else "")
                        except Exception as e:
                            print(f"::warning::debate failed: {e}")
                    th = da.thread(p["da"], p["sel"])
                    print(f"devil's advocate: {p['da']['level']} ({p['da']['score']}) vs {p['sel']}")
                except Exception as e:
                    print(f"::warning::devil's advocate failed: {e}")
            # Gemini says PASS (racing form read or the props' devil's advocate): not posted to Discord / the members'
            # app / the VIP ntfy. Jayden still gets it on his own channel, and it's logged (tier "held") so Gemini's
            # PASS calls keep getting graded, but held bets stay out of the public record
            # Dec 2026 record: props Gemini said PASS to beat the close 69% (CLV +3.3%) vs 55% for BACK, so on props
            # its PASS is a flag only now (GEMINI_HOLD_PROPS=1 brings the hold back). Racing PASS still holds.
            p["held"] = (p.get("gem") or {}).get("verdict") == "pass" \
                or (GEMINI_HOLD_PROPS and ((p.get("da") or {}).get("ai") or {}).get("verdict") == "pass")
            db = (p.get("da") or {}).get("debate") or {}
            cv = (db.get("claude") or {}).get("verdict")
            if (BOTH_PASS_SILENT and db.get("final") == "pass") or (CLAUDE_BACK_ONLY and cv == "pass"):
                # logged as held (graded, not in the public record), so we can see if skipping these was right
                p["held"] = p["silent"] = True
                print(f"silent ({'Gemini and Claude both' if db.get('final') == 'pass' else 'Claude'} PASS): {p['sel']}")
                sent.append(p)
                continue
            # no call from Claude (API down, daily cap, no Gemini call to argue with): not posted, but Jayden still
            # gets it on his own channel, so an outage can't stop the alerts without him noticing
            no_call = CLAUDE_BACK_ONLY and bool(p.get("log")) and cv != "back"
            if no_call:
                p["held"] = True
            if p["held"]:
                hw = "no call from Claude" if no_call else "Gemini PASS"
                print(f"held from Discord ({hw}): {p['sel']}")
                if TOPIC and _push(TOPIC, f"🙈 Held ({hw}) · " + title, lines, click=SITE + "/odds.html", actions=acts):
                    sent.append(p)
                continue
            if push(title, lines, click=SITE + "/odds.html", actions=acts):
                sent.append(p)
                book_stake(p, state, now)
            # app alerts: props by league to Daily card + VIP; game bets and racing value to VIP
            prop = bool((p.get("log") or {}).get("desc"))
            cat = "racing" if p["emoji"] in ("🏇", "🐕") else (str(p.get("lg") or "").lower() if prop else "games")
            if cat not in ("nba", "nbl", "nfl", "racing", "games"):
                cat = "games"
            why = (p.get("why") or [""])[0].split("\n\n")
            app_push(cat, title, lines[:2] + [w for w in why if w.startswith(("📈", "✅", "🤖"))][:2] or lines[:3],
                     (p.get("add") or SITE + "/odds.html"), alert_tier(p),
                     full=one_para(p, lines[:2] + [w for w in why if w.strip()]), thread=th, sent=(posted := []))
            try:   # live prices panel on those Discord messages (live_prices.py edits it every odds update)
                import live_prices
                live_prices.add(p, posted)
            except Exception as e:
                print(f"::warning::live prices: couldn't track {p['sel']}: {e}")   # Discord: every section (form, matchup, role, game, price, verdict)
        if len(new) > len(top):   # the rest in one summary
            rest = new[len(top):]
            lines = [f"+{p['edge']:.1f}% {p['text']} · {pstake(p):g}U" for p in rest[:10]]
            if len(rest) > 10:
                lines.append(f"+{len(rest) - 10} more on the odds tracker")
            if push(f"💰 {len(rest)} more value bets", lines, click=SITE + "/odds.html",
                    actions=[{"action": "view", "label": "Odds tracker", "url": SITE + "/odds.html", "clear": False}]):
                sent += rest
        fd = founder_day(state, now)
        for p in sent:
            if not p.get("held") and alert_tier(p) == "founder" and p["key"] not in fd["keys"]:
                fd["n"] += 1
                fd["keys"].append(p["key"])
        for p in sent:
            state[p["key"]] = {"edge": p["edge"], "price": p["price"], "tag": p["tag"], "at": now.isoformat(),
                               **({"gem": p["gem"]["verdict"]} if p.get("gem") else {}),   # racing: Gemini's call, graded by racing_log.py
                               **({"cv": p["da"]["debate"]["claude"]["verdict"]} if (p.get("da") or {}).get("debate") else {}),   # bet of the day needs Claude's BACK
                               **({"u": pstake(p)} if p.get("log") and not p.get("held") else {}),   # stake posted: a re-alert keeps it
                               **({"silent": True} if p.get("silent") else {}),   # both AIs PASS: nobody was alerted
                               **({"held": True} if p.get("held") else {})}   # Gemini PASS: not posted to Discord
            if p.get("ck"):
                state[p["ck"]] = state[p["key"]]
            if p.get("gk") and not p.get("held"):
                state[p["gk"]] = {"at": now.isoformat(), "edge": 0, "price": 0, "tag": ""}
        # hand every sent bet to the bet log (bet_log.py scores it on closing price + result)
        rows = [{**p["log"], "id": p["key"] + "|" + p.get("start", ""), "price": p["price"], "book": p["book"],
                 "edge": p["edge"], "stake": pstake(p), "sel": p["sel"], "game": p.get("game", ""),
                 "lg": p.get("lg", ""), "start": p.get("start", ""),
                 # who got it in the app: props go to Daily card + VIP, game bets and racing to VIP only
                 "tier": "held" if p.get("held") else alert_tier(p),   # held = Gemini PASS, never posted
                 # devil's advocate's case against (flag only), so the bet log can show if it's worth listening to
                 **({"sm": steam(p.get("src_item")).get("pct")} if steam(p.get("src_item")) else {}),   # sharp move at alert time
                 **({"da": p["da"]["score"]} if p.get("da") else {}),
                 **({"dai": p["da"]["ai"]["level"]} if (p.get("da") or {}).get("ai") else {}),
                 **({"dav": p["da"]["ai"]["verdict"]} if ((p.get("da") or {}).get("ai") or {}).get("verdict") else {}),
                 # Claude vs Gemini debate: Claude's call ("cv") and the final after Gemini's reply ("dbt": back/pass/split)
                 **({"cv": p["da"]["debate"]["claude"]["verdict"], "dbt": p["da"]["debate"]["final"]}
                    if (p.get("da") or {}).get("debate") else {})}
                for p in sent if p.get("log") and p.get("start")]
        try:
            old = load(os.path.join(OUT, "new_alerts.json"), [])
            with open(os.path.join(OUT, "new_alerts.json"), "w") as f:
                json.dump(old + rows, f)
        except Exception as e:
            print(f"::warning::couldn't hand alerts to the bet log: {e}")
    try:   # what the rules turned down, for the bet log to grade on CLV (never posted, not in the record)
        rows = [{**p["log"], "id": p["key"] + "|" + p.get("start", ""), "price": p["price"], "book": p["book"],
                 "edge": p["edge"], "sel": p["sel"], "lg": p.get("lg", ""), "start": p.get("start", ""), "why": why[:120]}
                for p, why in SKIPS if p.get("log") and p.get("start") and p["log"].get("ev")]
        if rows:
            old = load(os.path.join(OUT, "new_skips.json"), [])
            seen_ids = {r["id"] for r in old}
            with open(os.path.join(OUT, "new_skips.json"), "w") as f:
                json.dump(old + [r for r in rows if r["id"] not in seen_ids], f)
    except Exception as e:
        print(f"::warning::couldn't log skipped bets: {e}")
    try:   # after the alerts, so today's bets already have Claude's call
        bet_of_day(now, state)
    except Exception as e:
        print(f"::warning::bet of the day failed: {e}")
    try:
        founder_floor(now, state, mute)
    except Exception as e:
        print(f"::warning::founder top-up failed: {e}")
    try:
        feed_warning(state, now)
    except Exception as e:
        print(f"::warning::feed warning failed: {e}")
    arb_sent = 0
    try:
        arb_sent = send_arbs(state, now) or 0
    except Exception as e:
        print(f"::warning::arb alerts failed: {e}")
    # every update: a short status ping to Jayden's own channel only (UPDATE_PING=1), even when nothing is new
    # only when something changed: new value bets or new arbs (no repeat "nothing new" pings)
    new = [p for p in new if not p.get("silent")]
    if os.environ.get("UPDATE_PING") == "1" and TOPIC and (new or arb_sent):
        allv = sorted((p for p in collect(now) if not (state.get(p["key"]) or state.get(same_bet(p) or "") or {}).get("silent")),
                      key=lambda x: -x["edge"])
        when = datetime.now(SYD).strftime("%-I:%M%p").lower()
        lines = [f"{len(allv)} value bets live · {len(new)} new this update" + (f" · {arb_sent} new arbs" if arb_sent else ""),
                 f"Best Betfair arb right now: {BEST_ARB:.2f}%" if BEST_ARB is not None else "No Betfair arbs right now"]
        if allv:
            lines.append("Top value:")
            for p in allv[:3]:
                lines.append(f"+{p['edge']:.1f}% {p['text']} · {pstake(p):g}U")   # one line each: the write-ups went out in the bet's own alert
        try:
            _push(TOPIC, f"📊 Odds updated {when}", lines, click=SITE + "/odds.html", priority=3)
        except Exception as e:
            print(f"::warning::update ping failed: {e}")
    with open(state_path, "w") as f:
        json.dump(state, f, separators=(",", ":"))


if __name__ == "__main__":
    main()
