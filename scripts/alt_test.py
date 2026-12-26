"""Background test: are NBA alternate Overs (15+, 20+ ...) worth alerting when priced off Pinnacle's MAIN line?

Pinnacle rarely posts alternates, so the alerts can't price them. This estimates the fair chance from Pinnacle's
main line, logs the ones that look like value, and grades them. It never alerts anything: the only push is one
summary to Jayden when the test ends. Nothing here feeds value_alerts.py, the record page or the model review.

  estimate - negative binomial (whole-number stats, fatter tail than a normal curve). Its mean is set so the chance
             of clearing the main line equals Pinnacle's no-vig chance; its spread comes from the player's own games,
             pulled toward a typical spread for that stat.
  log      - inside EARLY_HOURS of the start, team's lineup confirmed, form backs it, MIN_EDGE+ over the estimate.
             One per player + stat per game (the first seen, best edge), so a ladder doesn't count five times.
  close    - re-estimated until the start. It uses the same curve as the pick, so a wrong curve would flatter it:
             it shows whether the main line moved our way, NOT that the estimate is right. Two checks can show that:
             the results, and FanDuel's own price on the same alternate when it has one ("fd").
  verdict  - after TEST_DAYS and MIN_GRADED results (or GIVE_UP_DAYS): profit, close, and expected v actual wins.

State: odds-data/alt_log.json (encrypted with ODDS_ALERTS_KEY). Actions logs are public: totals only, never a pick.
Env: ODDS_ALERTS_KEY, ODDS_PAGE_PASSWORD, NTFY_TOPIC (the one summary)
"""
import json, os, re, sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bet_log, picks

PATH = os.path.join(bet_log.OUT, "alt_log.json")
SPORT = "basketball_nba"
# typical game-to-game variance / mean for each stat, used until the player has enough games of his own
SPREAD = {"player_points": 2.4, "player_rebounds": 1.5, "player_assists": 1.4, "player_threes": 1.25,
          "player_points_rebounds_assists": 2.4}
PRIOR_GAMES = 15
MIN_GAMES = 8
MIN_EDGE = 6.0                    # same bar as the live Overs
MIN_PRICE, MAX_PRICE = 1.30, 3.5
FD_MARGIN = 0.94                  # FanDuel alternates are Over-only: take ~6% off for its margin
TEST_DAYS, GIVE_UP_DAYS, MIN_GRADED = 14, 42, 50
SKIP_BOOKS = {"betfair_ex_au", "pinnacle"}


# ---------------- estimate ----------------
def over_chance(mean, disp, line):
    """P(stat > line) for a negative binomial with this mean and variance = disp * mean."""
    r, q = mean / (disp - 1), (disp - 1) / disp
    pmf = (1 / disp) ** r
    cdf = pmf
    for k in range(1, int(line // 1) + 1):
        pmf *= (k - 1 + r) / k * q
        cdf += pmf
    return max(0.0, 1 - cdf)


def mean_for(chance, disp, line):
    lo, hi = 0.01, line * 4 + 10
    for _ in range(50):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if over_chance(mid, disp, line) < chance else (lo, mid)
    return (lo + hi) / 2


def spread(vals, mk):
    n = len(vals)
    if n < 2 or not sum(vals):
        return SPREAD[mk]
    m = sum(vals) / n
    own = sum((v - m) ** 2 for v in vals) / (n - 1) / m
    return min(5.0, max(1.05, (n * own + PRIOR_GAMES * SPREAD[mk]) / (n + PRIOR_GAMES)))


def half(x):
    return x is not None and abs(float(x) % 1 - 0.5) < 1e-9


def sharp_lines(ev, mk, desc):
    """{line: Pinnacle's no-vig chance of the Over}, two-sided lines only."""
    sides = {}
    for o in bet_log._outcomes(ev.get("sharp") or {}, mk):
        if (o.get("description") or "") == desc and half(o.get("point")):
            sides.setdefault(float(o["point"]), {})[o["name"]] = o["price"]
    return {p: (1 / s["Over"]) / (1 / s["Over"] + 1 / s["Under"]) for p, s in sides.items() if "Over" in s and "Under" in s}


def main_line(ev, mk, desc):
    ls = sharp_lines(ev, mk, desc)
    if not ls:
        return None, None
    p = min(ls, key=lambda k: abs(ls[k] - 0.5))
    return p, ls[p]


def estimate(ev, mk, desc, point, disp):
    p, q = main_line(ev, mk, desc)
    if p is None or p == point:
        return None
    return over_chance(mean_for(q, disp, p), disp, point)


def fd_price(ev, mk, desc, point):
    ps = [o["price"] for o in bet_log._outcomes(ev.get("sharp2") or {}, mk)
          if (o.get("description") or "") == desc and o.get("name") == "Over" and o.get("point") == point]
    return max(ps) if ps else None


# ---------------- finding them ----------------
def find(ev, stats, confirmed, now, funnel):
    """Best alternate Over per player + stat in this game."""
    import hot, value_alerts
    hrs = (bet_log._parse(ev["commence_time"]) - now).total_seconds() / 3600
    if not 0 < hrs <= value_alerts.EARLY_HOURS:
        return []
    try:   # prices older than the re-pull cycle aren't prices we could still get
        if now - bet_log._parse(ev["fetched"]) > timedelta(minutes=60):
            return []
    except Exception:
        return []
    funnel["games"] += 1
    prices = {}
    for bk in ev.get("bookmakers", []):
        if bk["key"] in SKIP_BOOKS or (picks.MY_BOOKS and bk["key"] not in picks.MY_BOOKS):
            continue
        for m in bk.get("markets", []):
            mk = m["key"].replace("_alternate", "")
            if mk not in SPREAD or not m["key"].endswith("_alternate"):
                continue
            for o in m.get("outcomes", []):
                if o.get("name") == "Over" and o.get("description") and half(o.get("point")):
                    k = (mk, o["description"], float(o["point"]))
                    if o["price"] > prices.get(k, (0, ""))[0]:
                        prices[k] = (o["price"], bk["key"])
    teams = stats.get("teams") or {}
    h, a = teams.get(ev["home_team"]), teams.get(ev["away_team"])
    best = {}
    for (mk, desc, pt), (price, book) in prices.items():
        if not MIN_PRICE <= price <= MAX_PRICE:
            continue
        funnel["prices"] += 1
        if pt in sharp_lines(ev, mk, desc):
            continue   # Pinnacle prices this exact line: the live alerts already cover it
        p = (stats.get("players") or {}).get((stats.get("by") or {}).get(desc, ""))
        if not p or p.get("team") not in confirmed:
            continue
        gs, _ = hot.team_games(p, [g for g in p.get("g", []) if g[3] > 0], h, a, SPORT)
        if len(gs) < MIN_GAMES:
            continue
        vals = [bet_log.STATF[mk](g) for g in gs]
        disp = spread(vals, mk)
        est = estimate(ev, mk, desc, pt, disp)
        if est is None:
            continue
        funnel["priced"] += 1
        edge = (price * est - 1) * 100
        last = vals[:15]
        form = [sum(v > pt for v in last), len(last)]
        if edge < MIN_EDGE or not value_alerts.backed(form):
            continue
        row = {"id": f"{ev['id']}|{mk}|{desc}", "ev": ev["id"], "sport_key": SPORT, "start": ev["commence_time"],
               "mk": mk, "desc": desc, "side": "Over", "point": pt, "price": price, "book": book,
               "est": round(est, 4), "edge": round(edge, 1), "disp": round(disp, 3), "form": form,
               "main": main_line(ev, mk, desc)[0], "t": now.isoformat(), "fd": fd_price(ev, mk, desc, pt),
               "clv": None, "result": None}
        if row["id"] not in best or edge > best[row["id"]]["edge"]:
            best[row["id"]] = row
    return list(best.values())


def update_close(b, ev, now):
    if bet_log._parse(b["start"]) <= now:
        b["closed"] = True
        if b.get("close_t") is None or bet_log._parse(b["start"]) - bet_log._parse(b["close_t"]) > bet_log.CLOSE_MAX_AGE:
            b["clv"] = None   # last look was too long before the start to be a close
        return
    if not ev or not ev.get("fetched"):
        return
    exact = sharp_lines(ev, b["mk"], b["desc"]).get(b["point"])   # the main line moved onto our number
    est = exact or estimate(ev, b["mk"], b["desc"], b["point"], b["disp"])
    if est:
        b["clv"] = round((b["price"] * est - 1) * 100, 2)
        b["close_t"] = ev["fetched"]
    b["fd"] = fd_price(ev, b["mk"], b["desc"], b["point"]) or b.get("fd")


# ---------------- summary ----------------
def summary(bets):
    gr = [b for b in bets if b.get("result") in ("win", "loss")]
    clv = [b["clv"] for b in bets if b.get("closed") and b.get("clv") is not None]
    fd = [(b["price"] * FD_MARGIN / b["fd"] - 1) * 100 for b in bets if b.get("closed") and b.get("fd")]
    avg = lambda xs: sum(xs) / len(xs) if xs else None
    w = sum(b["result"] == "win" for b in gr)
    return {"n": len(bets), "graded": len(gr), "w": w, "l": len(gr) - w,
            "units": sum(b["price"] - 1 if b["result"] == "win" else -1 for b in gr),
            "exp": sum(b["est"] for b in gr), "clv": avg(clv), "fd": avg(fd), "fd_n": len(fd)}


def report(s):
    out = [f"{s['w']}-{s['l']}, {s['units']:+.1f}u at 1u each ({s['n']} logged)"]
    if s["graded"]:
        out.append(f"Wins: model expected {s['exp']:.0f}, got {s['w']}")
    if s["clv"] is not None:
        out.append(f"Closing edge: {s['clv']:+.1f}% (same estimate, so only a guide)")
    if s["fd"] is not None:
        out.append(f"v FanDuel's own alt price: {s['fd']:+.1f}% ({s['fd_n']} bets)")
    if s["graded"] < MIN_GRADED:
        out.append("Not enough results to call it. Leave alts off.")
    elif s["units"] > 0 and (s["clv"] or 0) > 0 and (s["fd"] is None or s["fd"] > 0):
        out.append("Passed. Still a small sample: tell Claude if you want alts switched on.")
    else:
        out.append("Didn't pass. Leave alts off.")
    return out


def main():
    key = os.environ.get("ODDS_ALERTS_KEY", "").strip()
    if not key:
        print("alt test: ODDS_ALERTS_KEY not set, skipping")
        return
    now = datetime.now(timezone.utc)
    log = {"began": now.isoformat(), "bets": [], "done": False}
    if os.path.exists(PATH):   # unreadable = stop here (an error), never start again over the top of it
        with open(PATH) as f:
            log = picks.decrypt_with_key(json.load(f), key)
    if log.get("done"):
        print("alt test: finished")
        return
    data = bet_log.load_data()
    evs = {e["id"]: e for e in ((data.get("props") or {}).get("events") or []) if e.get("sport_key") == SPORT}
    stats = data.get("stats") or {}
    bets, age = log["bets"], now - bet_log._parse(log["began"])
    funnel = {"games": 0, "prices": 0, "priced": 0}

    if age < timedelta(days=TEST_DAYS) or sum(b.get("result") in ("win", "loss") for b in bets) < MIN_GRADED:
        import value_alerts
        av = value_alerts.availability()
        have = {b["id"] for b in bets}
        for ev in evs.values() if av else []:
            bets += [b for b in find(ev, stats.get("nba") or {}, av.confirmed, now, funnel) if b["id"] not in have]
    for b in bets:
        if not b.get("closed"):
            update_close(b, evs.get(b["ev"]), now)
        start = bet_log._parse(b["start"])
        if b.get("result") is None and now - start > bet_log.GRADE_AFTER:
            b["result"] = bet_log.grade_prop(b, stats) or ("ungraded" if now - start > bet_log.GIVE_UP else None)

    s = summary(bets)
    if age >= timedelta(days=TEST_DAYS) and (s["graded"] >= MIN_GRADED or age >= timedelta(days=GIVE_UP_DAYS)):
        lines = report(s)
        topic = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("NTFY_TOPIC", ""))
        if topic:
            import value_alerts
            log["done"] = bool(value_alerts._push(topic, "🧪 NBA alt lines test: result", lines, priority=3))
    with open(PATH, "w") as f:
        json.dump(picks.encrypt_with_key(log, key), f)
    print(f"alt test: day {age.days + 1}, {funnel['games']} games in range, {funnel['prices']} alt prices, "
          f"{funnel['priced']} priced off Pinnacle, {s['n']} logged, {s['graded']} graded")


if __name__ == "__main__":
    main()
