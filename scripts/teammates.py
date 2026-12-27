"""Who else is in doubt or out on an NBA player's team tonight, and how he goes without them (for props).

28 Dec 2026: Maxey Under 26.5 went out with LeBron out, Embiid doubtful and no lineup confirmed. The write-up missed LeBron and
the form mixed in games they both played.

look(...) -> {"team", "doubt": [{n, s, min}], "out": [{n, s, min}], "wo": [hits, games], "avg", "with", "ok"} or None (can't tell).
  doubt = him, or a main teammate, not settled yet (Doubtful / Questionable / Day-To-Day, and the lineup isn't confirmed)
  out   = main teammates who won't play: ruled Out, or in doubt and then left out of the confirmed starters
  wo    = this bet's record in his games this season without ANY of them ("with" = his average in the rest)
  ok    = his team's starting lineup is confirmed
"""
import os

MAIN_MINS = float(os.environ.get("MATE_MAIN_MINS", "28"))   # a main teammate averages this many minutes...
MAIN_GAMES = 3                                              # ...over 3+ games (someone out all season isn't in his form anyway)
DOUBT = {"Doubtful": "doubtful", "Questionable": "questionable", "Day-To-Day": "a game-time call"}
WO_MAX = 15


def look(desc, side, point, mk, game, stats, avail):
    import hot
    from injuries import key
    players, by, teams = stats.get("players") or {}, stats.get("by") or {}, stats.get("teams") or {}
    p = players.get(by.get(desc, ""))
    if not p or not p.get("team") or mk not in hot.STAT or side not in ("Over", "Under") or not isinstance(point, (int, float)) or not avail:
        return None
    team, me = p["team"], key(p.get("n") or desc)
    sure = team in avail.confirmed
    doubt, out, gone = [], [], []
    for q in players.values():
        if q.get("team") != team:
            continue
        k = key(q.get("n"))
        s = avail.inj.get(k, "")
        gs = [g for g in q.get("g", []) if g[3] > 0]
        mins = sum(g[3] for g in gs) / len(gs) if gs else 0
        if s not in DOUBT and s != "Out" or (k != me and (len(gs) < MAIN_GAMES or mins < MAIN_MINS)):
            continue
        row = {"n": q.get("n"), "s": s, "min": round(mins)}
        if s in DOUBT and not sure:
            doubt.append(row)
        elif k != me and not (s in DOUBT and k in avail.starters):
            out.append(row)
            gone.append({(g[0], g[1]) for g in gs})   # date + opponent: a game he played for another team isn't one of these
    names = [x.strip() for x in str(game or "").replace(" @ ", " v ").split(" v ")]
    abbrs = [teams.get(n) for n in names]
    mine, _ = hot.team_games(p, [g for g in p.get("g", []) if g[3] > 0], *(abbrs + [None, None])[:2], "basketball_nba")
    mine = hot.clean_games(mine, "basketball_nba", p.get("pos"))
    f = hot.STAT[mk][1]
    r = {"team": team, "ok": sure, "doubt": sorted(doubt, key=lambda x: -x["min"]), "out": sorted(out, key=lambda x: -x["min"])}
    if out:
        apart = [g for g in mine if not any((g[0], g[1]) in d for d in gone)][:WO_MAX]
        rest = [g for g in mine if any((g[0], g[1]) in d for d in gone)]
        avg = lambda xs: round(sum(f(g) for g in xs) / len(xs), 1) if xs else None
        r.update(wo=[sum(1 for g in apart if (f(g) < point if side == "Under" else f(g) > point)), len(apart)], avg=avg(apart), **{"with": avg(rest)})
    return r


def _names(rows, tag=False):
    xs = [x["n"] + (f" ({DOUBT.get(x['s'], x['s'].lower())})" if tag else "") for x in rows]
    return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " and " + xs[-1]


def words(m, player, side):
    """One paragraph for the write-up, or ""."""
    if not m:
        return ""
    me, bits = str(player or "He").split()[-1], []
    if m.get("out"):
        them = "him" if len(m["out"]) == 1 else "any of them"
        bits.append(f"{_names(m['out'])} {'is' if len(m['out']) == 1 else 'are'} out.")
        h, n = m.get("wo") or [0, 0]
        if n:
            w = f" ({m['with']} with {'him' if len(m['out']) == 1 else 'at least one of them'})" if m.get("with") is not None else ""
            bits.append(f"In {n} game{'' if n == 1 else 's'} without {them}, {me} has averaged {m['avg']}{w} and the {side} has landed {h} of {n}.")
        else:
            bits.append(f"{me} hasn't played a game without {them} this season.")
    if m.get("doubt"):
        bits.append(f"Still up in the air: {_names(m['doubt'], True)}.")
    return "🚑 Teammates: " + " ".join(bits) if bits else ""


def annotate(rows, stats, avail):
    """Adds "mates" to each NBA player prop in a list (Hot stats items or odds-tracker overlays) and the paragraph to its write-up."""
    n = 0
    for o in rows or ():
        if (o.get("sk") or o.get("sport_key")) != "basketball_nba" or not o.get("desc"):
            continue
        side = o.get("side") or "Over"   # Hot stats value props are all Overs
        try:
            m = look(o["desc"], side, o.get("point"), str(o.get("mk") or "").replace("_alternate", ""), o.get("game"), stats, avail)
        except Exception as e:
            print(f"::warning::teammate check failed for {o['desc']}: {type(e).__name__} {e}")
            m = None
        if not m:
            continue
        o["mates"] = m
        n += 1
        t = words(m, o["desc"], side)
        if t and t not in str(o.get("why") or ""):
            o["why"] = (str(o.get("why") or "") + "\n\n" + t).strip()
    return n
