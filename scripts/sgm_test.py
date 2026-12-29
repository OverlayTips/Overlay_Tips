"""Background test: can we price a same-player SGM (points + threes, e.g. 25+ points & 2+ threes) properly?

The two legs help each other, so multiplying them overstates the fair price. This works out the real chance of both,
logs it, and checks it against results. It never alerts anything: one summary goes to Jayden when the test ends.
Nothing here feeds value_alerts.py, sgm.py, the record page or the model review.

  legs     - each leg's chance is Pinnacle's no-vig chance, or alt_test.py's estimate off Pinnacle's main line.
  link     - how closely his points and threes move together, game by game, pulled toward the average for
             players who score like him (big scorers' points lean less on threes). Joined with a two-way normal curve (Gaussian copula).
  log      - one combo per player per game: both legs at the same bookie, team's lineup confirmed, fair price
             nearest TARGET. Every one is logged, value or not: this tests the PRICE, it isn't a list of bets.
  verdict  - expected v actual hits, and whether it predicts better than just multiplying the legs.

The odds feed has no SGM prices, so this can't measure profit. "mult" is the bookie's two legs multiplied, a rough
ceiling on its SGM price: if that is under "need" the SGM almost certainly isn't value.

SGM_LIST=1 (off by default) also sends Jayden one list a day of combos worth checking by hand in the bookie's app.

State: odds-data/sgm_log.json (encrypted with ODDS_ALERTS_KEY). Actions logs are public: totals only, never a pick.
Env: ODDS_ALERTS_KEY, ODDS_PAGE_PASSWORD, NTFY_TOPIC, SGM_LIST
"""
import json, math, os, re, sys
from datetime import datetime, timedelta, timezone
from statistics import NormalDist

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import alt_test, bet_log, picks

PATH = os.path.join(bet_log.OUT, "sgm_log.json")
SPORT = "basketball_nba"
PTS, THREES = "player_points", "player_threes"
STAR_PPG = 16
LINK = {False: 0.74, True: 0.65}  # under / over STAR_PPG a game (2024-25 and 2025-26 seasons), used until there are
                                  # POOL_MIN players with enough games to average
LINK_GAMES = 40                   # how many games the all-player average counts for against his own
POOL_MIN = 20
MIN_GAMES = 10
TARGET, MIN_FAIR, MAX_FAIR = 1.80, 1.35, 2.75
MARGIN = 1.10                     # take nothing under fair + 10%: the link is an estimate
TEST_DAYS, GIVE_UP_DAYS, MIN_GRADED = 21, 60, 300
LIST_MAX, LIST_HOURS = 6, (8, 12)   # Melbourne time
N = NormalDist()


# ---------------- maths ----------------
def both(p, q, r):
    """P(both legs hit) for legs with chances p and q whose underlying curves are correlated r."""
    p, q = (min(0.9999, max(0.0001, x)) for x in (p, q))
    r = min(0.95, max(-0.95, r))
    a, b = N.inv_cdf(p), N.inv_cdf(q)
    f = lambda t: math.exp(-(a * a - 2 * t * a * b + b * b) / (2 * (1 - t * t))) / (2 * math.pi * math.sqrt(1 - t * t))
    n = 40   # Simpson's rule, 0 to r
    h = r / n
    area = (f(0) + f(r) + sum((4 if i % 2 else 2) * f(i * h) for i in range(1, n))) * h / 3
    return min(p, q, max(p + q - 1, 0.0, p * q + area))


def scores(xs):
    """Values -> normal scores (ties share the average rank), so one 50-point night doesn't swing the link."""
    s, n = sorted(xs), len(xs)
    first, count = {}, {}
    for i, x in enumerate(s):
        first.setdefault(x, i)
        count[x] = count.get(x, 0) + 1
    return [N.inv_cdf((first[x] + count[x] / 2) / n) for x in xs]


def own_link(gs):
    """His points/threes correlation, or None when there isn't enough to measure."""
    if len(gs) < MIN_GAMES:
        return None
    x, y = (scores([bet_log.STATF[mk](g) for g in gs]) for mk in (PTS, THREES))
    mx, my = sum(x) / len(x), sum(y) / len(y)
    sx, sy = sum((v - mx) ** 2 for v in x), sum((v - my) ** 2 for v in y)
    if not sx or not sy:
        return None
    return sum((a - mx) * (b - my) for a, b in zip(x, y)) / math.sqrt(sx * sy)


def star(gs):
    return sum(g[4] for g in gs) / len(gs) >= STAR_PPG


def pool_link(players):
    """{big scorer?: average link}, over players who actually shoot threes, weighted by games."""
    rows = {False: [], True: []}
    for p in players:
        gs = [g for g in p.get("g", []) if g[3] > 0]
        if gs and sum(g[7] for g in gs) / len(gs) >= 1:
            r = own_link(gs)
            if r is not None:
                rows[star(gs)].append((r, len(gs)))
    return {k: sum(r * n for r, n in v) / sum(n for _, n in v) if len(v) >= POOL_MIN else LINK[k] for k, v in rows.items()}


def link(gs, pool):
    r, n, pool = own_link(gs), len(gs), pool[star(gs)]
    return pool if r is None else (n * r + LINK_GAMES * pool) / (n + LINK_GAMES)


def leg(ev, mk, desc, point, disp):
    return alt_test.sharp_lines(ev, mk, desc).get(point) or alt_test.estimate(ev, mk, desc, point, disp)


def need(fair):
    return math.ceil(round(fair * MARGIN * 100, 6)) / 100


# ---------------- finding them ----------------
def fresh(ev, now):
    try:
        return now - bet_log._parse(ev["fetched"]) <= timedelta(minutes=60)
    except Exception:
        return False


def coverage(evs, stats):
    """Is the data there? Players with a two-sided Pinnacle line for points, for threes, for both, and both + logs."""
    c = [0, 0, 0, 0]
    for ev in evs:
        have = {mk: {o.get("description") for o in bet_log._outcomes(ev.get("sharp") or {}, mk)
                     if alt_test.main_line(ev, mk, o.get("description") or "")[0] is not None} for mk in (PTS, THREES)}
        two = have[PTS] & have[THREES]
        logs = [d for d in two if len(((stats.get("players") or {}).get((stats.get("by") or {}).get(d, "")) or {}).get("g") or []) >= MIN_GAMES]
        c = [x + len(y) for x, y in zip(c, (have[PTS], have[THREES], two, logs))]
    return c


def find(ev, stats, av, pool, now, early=False):
    """early = don't wait for confirmed lineups (the morning list only, never the test)."""
    import hot, value_alerts
    hrs = (bet_log._parse(ev["commence_time"]) - now).total_seconds() / 3600
    if not 0 < hrs <= value_alerts.EARLY_HOURS or not fresh(ev, now):
        return []
    offers = {}   # player: {bookie: {market: {line: price}}}
    for bk in ev.get("bookmakers", []):
        if bk["key"] in alt_test.SKIP_BOOKS or (picks.MY_BOOKS and bk["key"] not in picks.MY_BOOKS):
            continue
        for mk in (PTS, THREES):
            for o in bet_log._outcomes(bk, mk):
                if o.get("name") == "Over" and o.get("description") and alt_test.half(o.get("point")):
                    ls = offers.setdefault(o["description"], {}).setdefault(bk["key"], {}).setdefault(mk, {})
                    ls[float(o["point"])] = max(o["price"], ls.get(float(o["point"]), 0))
    teams = stats.get("teams") or {}
    h, a = teams.get(ev["home_team"]), teams.get(ev["away_team"])
    out = []
    for desc, books in offers.items():
        p = (stats.get("players") or {}).get((stats.get("by") or {}).get(desc, ""))
        if not p or not (early or p.get("team") in av.confirmed):
            continue
        if av.check(desc)["s"] in ("Out", "Doubtful", "Questionable", "Day-To-Day"):
            continue
        gs, _ = hot.team_games(p, [g for g in p.get("g", []) if g[3] > 0], h, a, SPORT)
        if len(gs) < MIN_GAMES:
            continue
        r = link(gs, pool)
        disp = {mk: alt_test.spread([bet_log.STATF[mk](g) for g in gs], mk) for mk in (PTS, THREES)}
        chance = {(mk, pt): leg(ev, mk, desc, pt, disp[mk])
                  for mk in (PTS, THREES) for pt in {x for b in books.values() for x in b.get(mk, {})}}
        best = None
        for book, ms in books.items():
            for x, px in ms.get(PTS, {}).items():
                for y, py in ms.get(THREES, {}).items():
                    cx, cy = chance[PTS, x], chance[THREES, y]
                    if not cx or not cy:
                        continue
                    pb = both(cx, cy, r)
                    if not MIN_FAIR <= 1 / pb <= MAX_FAIR:
                        continue
                    rank = (-abs(1 / pb - TARGET), px * py)   # same combo at two bookies: the one paying more
                    if best is None or rank > best[0]:
                        best = (rank, book, x, y, cx, cy, pb, px * py)
        if best:
            _, book, x, y, cx, cy, pb, mult = best
            out.append({"id": f"{ev['id']}|{desc}", "ev": ev["id"], "start": ev["commence_time"], "desc": desc,
                        "x": x, "y": y, "disp": [round(disp[PTS], 3), round(disp[THREES], 3)], "r": round(r, 3),
                        "cx": round(cx, 4), "cy": round(cy, 4), "p": round(pb, 4), "fair": round(1 / pb, 2),
                        "need": need(1 / pb), "book": book, "mult": round(mult, 2), "t": now.isoformat(), "result": None})
    return out


def refresh(b, ev, now):
    """Keep the legs' chances current until the start, so the test isn't blamed for news that came later."""
    if not ev or bet_log._parse(b["start"]) <= now or not fresh(ev, now):
        return
    cx, cy = leg(ev, PTS, b["desc"], b["x"], b["disp"][0]), leg(ev, THREES, b["desc"], b["y"], b["disp"][1])
    if cx and cy:
        p = both(cx, cy, b["r"])
        b.update(cx=round(cx, 4), cy=round(cy, 4), p=round(p, 4), fair=round(1 / p, 2), need=need(1 / p))


def grade(b, stats, now):
    late = now - bet_log._parse(b["start"])
    if b.get("result") is not None or late <= bet_log.GRADE_AFTER:
        return
    rs = [bet_log.grade_prop({"sport_key": SPORT, "start": b["start"], "desc": b["desc"], "side": "Over",
                              "mk": mk, "point": pt}, stats) for mk, pt in ((PTS, b["x"]), (THREES, b["y"]))]
    if "void" in rs:
        b["result"] = "void"
    elif None not in rs:
        b["result"] = "win" if rs == ["win", "win"] else "loss"
    elif late > bet_log.GIVE_UP:
        b["result"] = "ungraded"


# ---------------- summary ----------------
def summary(bets):
    gr = [b for b in bets if b.get("result") in ("win", "loss")]
    hit = lambda b: 1.0 if b["result"] == "win" else 0.0
    exp, ind = sum(b["p"] for b in gr), sum(b["cx"] * b["cy"] for b in gr)
    sd = math.sqrt(sum(b["p"] * (1 - b["p"]) for b in gr)) if gr else 0
    return {"n": len(bets), "graded": len(gr), "w": int(sum(map(hit, gr))), "exp": exp, "ind": ind, "sd": sd,
            "err": sum((b["p"] - hit(b)) ** 2 for b in gr), "err_ind": sum((b["cx"] * b["cy"] - hit(b)) ** 2 for b in gr)}


def report(s):
    out = [f"{s['graded']} combos graded, both legs hit in {s['w']}",
           f"Our linked price expected {s['exp']:.0f}, multiplying the legs expected {s['ind']:.0f}"]
    if s["graded"] < MIN_GRADED:
        out.append("Not enough results to call it.")
    elif abs(s["w"] - s["exp"]) <= 1.64 * s["sd"] and s["err"] < s["err_ind"]:
        out.append("Passed: the fair prices hold up. That isn't proof of profit, it still needs real SGM prices.")
    else:
        out.append("Didn't pass. Don't use these prices.")
    return out


def daily_list(bets, now):
    """Combos still to start where the bookie's legs multiplied at least reach the price we'd need."""
    ok = [b for b in bets if b.get("result") is None and bet_log._parse(b["start"]) > now and b["mult"] >= b["need"]]
    ok.sort(key=lambda b: -b["mult"] / b["need"])
    return [f"{b['desc']} {b['x'] + 0.5:.0f}+ pts & {b['y'] + 0.5:.0f}+ threes: fair ${b['fair']:.2f}, need ${b['need']:.2f}+"
            for b in ok[:LIST_MAX]]


def main():
    key = os.environ.get("ODDS_ALERTS_KEY", "").strip()
    if not key:
        print("sgm test: ODDS_ALERTS_KEY not set, skipping")
        return
    now = datetime.now(timezone.utc)
    log = {"began": now.isoformat(), "bets": [], "done": False}
    if os.path.exists(PATH):   # unreadable = stop here (an error), never start again over the top of it
        with open(PATH) as f:
            log = picks.decrypt_with_key(json.load(f), key)
    if log.get("done"):
        print("sgm test: finished")
        return
    data = bet_log.load_data()
    evs = {e["id"]: e for e in ((data.get("props") or {}).get("events") or []) if e.get("sport_key") == SPORT}
    stats = data.get("stats") or {}
    nba = stats.get("nba") or {}
    bets, age = log["bets"], now - bet_log._parse(log["began"])
    topic = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("NTFY_TOPIC", ""))
    import value_alerts

    for b in bets:
        refresh(b, evs.get(b["ev"]), now)
        grade(b, stats, now)
    s, av = summary(bets), value_alerts.availability()
    pool = pool_link((nba.get("players") or {}).values())
    if age < timedelta(days=TEST_DAYS) or s["graded"] < MIN_GRADED:
        have = {b["id"] for b in bets}
        for ev in evs.values() if av else []:
            bets += [b for b in find(ev, nba, av, pool, now) if b["id"] not in have]
        s = summary(bets)

    if topic and os.environ.get("SGM_LIST") == "1":
        # lineups only confirm close to tip, too late for one list, so this one doesn't wait for them
        mel = now.astimezone(bet_log.MEL)
        day = mel.date().isoformat()
        if av and LIST_HOURS[0] <= mel.hour < LIST_HOURS[1] and log.get("list_day") != day:
            lines = daily_list([b for ev in evs.values() for b in find(ev, nba, av, pool, now, early=True)], now)
            if lines and value_alerts._push(topic, "🧪 SGM test: check these prices",
                                            lines + ["Test only, not tips. Lineups not confirmed yet."], priority=2):
                log["list_day"] = day
    if topic and age >= timedelta(days=TEST_DAYS) and (s["graded"] >= MIN_GRADED or age >= timedelta(days=GIVE_UP_DAYS)):
        log["done"] = bool(value_alerts._push(topic, "🧪 NBA SGM test: result", report(s), priority=3))
    with open(PATH, "w") as f:
        json.dump(picks.encrypt_with_key(log, key), f)
    c = coverage(evs.values(), nba)
    print(f"sgm test: day {age.days + 1}, {s['n']} logged, {s['graded']} graded; Pinnacle lines now: {c[0]} points, "
          f"{c[1]} threes, {c[2]} both, {c[3]} with {MIN_GAMES}+ games; link {pool[False]:.2f} / {pool[True]:.2f}")


if __name__ == "__main__":
    main()
