"""NFL version of the NBA prop projection (matchups.py + hot.py), built from the NFL logs we already have (nfl_stats.py).

Same idea, with workload where the NBA model has minutes:
  volume(...)   projected workload tonight (targets / carries / pass attempts): recent games, a missing teammate's
                share, and the spread (big favourites run more and throw less, big underdogs the other way)
  matchup(...)  what tonight's opponent gives up to his position for this stat, per unit of workload v the league
  pace(...)     how many plays tonight's game should have v an average one
  project(...)  workload x his rate x matchup x pace -> the average we expect, and the chance of beating the line
No extra API calls. Everything's best effort: None means "can't tell", and the caller keeps the old form number.
Row: [date, opp, '@'|'vs', 1, pyd, ptd, cmp, patt, int, ryd, ratt, rec, ryds, tgt, team]
"""
import math

PATT, RATT, TGT = 7, 10, 13
USE = {"player_pass_yds": PATT, "player_pass_tds": PATT, "player_pass_completions": PATT, "player_pass_attempts": PATT,
       "player_rush_yds": RATT, "player_rush_attempts": RATT, "player_receptions": TGT, "player_reception_yds": TGT}
WORD = {PATT: "pass attempts", RATT: "carries", TGT: "targets"}
POS = {"FB": "RB"}
MIN_GAMES = 4          # games needed before we project him
MIN_LOAD = 2.0         # ...and this much workload a game (a gadget player's rate means nothing)
MATCH_W, PACE_W = 0.5, 0.0   # matchup weight same as the NBA model. Pace is off: it made 2024-25 predictions slightly worse
MIN_DEF_GAMES = 4      # games a defence needs before we trust what it gives up


def _avg(xs):
    return sum(xs) / len(xs) if xs else 0.0


def pos_of(p):
    return POS.get(p.get("pos"), p.get("pos"))


def load(mk):
    i = USE.get(mk)
    return (lambda g: g[i] or 0) if i is not None else None


def context(players):
    """{"for": {team: plays a game}, "vs": {team: plays its opponents run}, "lg": average} from every logged game."""
    per = {}
    for p in players.values():
        for g in p.get("g", []):
            t = g[-1] if isinstance(g[-1], str) and g[-1] else p.get("team")
            k = (t, g[1], g[0])
            per[k] = per.get(k, 0) + (g[PATT] or 0) + (g[RATT] or 0)
    f, v = {}, {}
    for (t, o, _), n in per.items():
        if n < 25:   # a game with half its box score missing
            continue
        f.setdefault(t, []).append(n)
        v.setdefault(o, []).append(n)
    return {"for": {t: _avg(x) for t, x in f.items() if len(x) >= 3}, "vs": {t: _avg(x) for t, x in v.items() if len(x) >= 3},
            "lg": _avg([n for x in f.values() for n in x])}


def pace(ctx, team, opp):
    """Expected plays tonight v league average, in % (his team's usual and what the opponent's defence usually faces)."""
    a, b, lg = ctx["for"].get(team), ctx["vs"].get(opp), ctx["lg"]
    return round(((a + b) / 2 / lg - 1) * 100, 1) if a and b and lg else None


def defence(players, mk, f):
    """{(opp, position): ratio} = stat allowed per unit of workload v the league (per game when the stat IS the workload)."""
    ld, same = load(mk), mk in ("player_pass_attempts", "player_rush_attempts")
    s, w, d = {}, {}, {}
    for p in players.values():
        pos = pos_of(p)
        if pos not in ("QB", "RB", "WR", "TE"):
            continue
        for g in p.get("g", []):
            k = (g[1], pos)
            s[k] = s.get(k, 0) + f(g)
            w[k] = w.get(k, 0) + ld(g)
            d.setdefault(k, set()).add(g[0])
    out = {}
    for pos in ("QB", "RB", "WR", "TE"):
        ks = [k for k in s if k[1] == pos and len(d[k]) >= MIN_DEF_GAMES]
        val = {k: s[k] / (len(d[k]) if same else w[k]) for k in ks if same or w[k] >= 20}
        lg = _avg(list(val.values()))
        if len(val) >= 20 and lg > 0:
            out.update({k: v / lg for k, v in val.items()})
    return out


def volume(p, gs, mk, mates=None, out_keys=(), spread=None):
    """Projected workload tonight: {"n", "l5", "l10", "what", "why"} or None. gs = his usable games, newest first."""
    ld = load(mk)
    if not ld or len(gs) < MIN_GAMES:
        return None
    w = [ld(g) for g in gs]
    l5, l10 = _avg(w[:5]), _avg(w[:10])
    base = 0.5 * l5 + 0.3 * l10 + 0.2 * _avg(w)
    if base < MIN_LOAD:
        return None
    why, i, group = [], USE[mk], (("RB",) if USE[mk] == RATT else ("WR", "TE", "RB"))
    if i != PATT and pos_of(p) != "QB":   # a missing teammate's targets / carries get shared round the others who do that job
        freed = 0.0
        for k, t in (mates or {}).items():
            tg = t.get("g", [])[:10]
            if k not in out_keys or pos_of(t) not in group or not tg:
                continue
            tl, played = _avg([ld(g) for g in tg]), {g[0] for g in tg}
            # only a fresh absence counts: if he already missed some of the last 5, it's in the recent numbers
            if tl >= 4 and sum(1 for g in gs[:5] if g[0] in played) >= 4:
                freed += tl
        if freed:
            team = 26.0 if i == RATT else 33.0
            add = min(0.35 * base, freed * base / max(12.0, team - freed) * SHARE)
            base += add
            why.append(f"+{add:.1f} with a teammate out")
    if spread is not None and abs(spread) >= 3.5:
        k = min(10.0, abs(spread)) / 100 * SCRIPT[i] * (1 if spread < 0 else -1)
        base *= 1 + k
        if abs(k) >= 0.04:
            why.append("big favourites" if spread < 0 else "big underdogs")
    return {"n": round(min(base, max(w[:10]) * 1.15), 1), "l5": round(l5, 1), "l10": round(l10, 1), "what": WORD[i], "why": why}


SHARE = 0.3   # how much of a missing teammate's work gets passed on (NBA uses 0.6; 0.3 tested best on 2024-25)
SCRIPT = {RATT: 1.0, PATT: -0.5, TGT: -0.5}   # % workload change per point of spread, for a favourite


def _over(line, mean, sd):
    """Chance of going over the line on a gamma curve: like a bell curve, but lopsided the way NFL numbers are
    (lots of ordinary games, a few huge ones), so the average sits above the typical game."""
    k, x = (mean / sd) ** 2, max(0.0, line) * mean / sd ** 2
    if x <= 0:
        return 1.0
    if x > k + 60 + 12 * math.sqrt(k):
        return 0.0
    t = tot = 1 / k   # series for the lower incomplete gamma function
    n = k
    for _ in range(2000):
        n += 1
        t *= x / n
        tot += t
        if t < tot * 1e-9:
            break
    return max(0.0, min(1.0, 1 - tot * math.exp(-x + k * math.log(x) - math.lgamma(k))))


def project(gs, mk, f, line, vol, ratio=None, pc=None):
    """(expected stat, chance of going OVER the line) or None. gs = the games his form is judged on."""
    ld = load(mk)
    tot = sum(ld(g) for g in gs)
    if not vol or tot <= 0:
        return None
    mean = sum(f(g) for g in gs) / tot * vol["n"]
    if ratio:
        mean *= max(0.85, min(1.15, 1 + MATCH_W * (ratio - 1)))
    if pc is not None:
        mean *= 1 + PACE_W * pc / 100
    vals = [f(g) for g in gs]
    m = _avg(vals)
    sd = max((sum((v - m) ** 2 for v in vals) / max(1, len(vals) - 1)) ** 0.5, 0.9 * math.sqrt(max(mean, 0.5)), 0.8)
    return mean, _over(line, mean, sd)
