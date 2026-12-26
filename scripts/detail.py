"""The numbers behind a player prop alert: a second embed on the Discord message, under the live prices panel.

The alert's write-up says "6 of his last 8, averaging 6.5". This shows the working: the game log (split into the
parts of a combo stat), hit rates, spread of results, how many minutes he needs to get to the line, home/away, the
matchup v his position, who's out on both teams, and how the fair price has moved.

card(data, it, lineups, now) -> embed dict or None. data = data.json (bet_log.load_data), it = a live_prices.py item.
Display only: nothing here feeds the model, the alert filters or the founder rules. The game window is the same one
the write-up uses (current team, minus games he left hurt), so the two always agree. Anything missing is left out.
"""
from datetime import datetime, timedelta
from statistics import median

import hot, injuries, matchups
from writeup import _ord, _the, _LG, POS

SHOW = 10
BLUE = 0x3498DB
PARTS = {"player_points_rebounds_assists": (("p", 4), ("r", 5), ("a", 6)), "player_points_rebounds": (("p", 4), ("r", 5)),
         "player_points_assists": (("p", 4), ("a", 6)), "player_rebounds_assists": (("r", 5), ("a", 6))}
NFL_PARTS = {"player_reception_yds": (("rec", 11),), "player_rush_yds": (("car", 10),), "player_pass_yds": (("att", 7),),
             "player_receptions": (("tgt", 13),), "player_pass_completions": (("att", 7),), "player_pass_tds": (("att", 7),)}
SHORT = {"Questionable": "Q", "Day-To-Day": "GTD", "Doubtful": "doubtful"}


def _avg(xs):
    return sum(xs) / len(xs)


def _day(s):
    d = datetime.fromisoformat(s[:10])
    return f"{d.day:>2} {d.strftime('%b')}"


def _game(lineups, home, away, start):
    """(his game's entry in lineups.json) if it's really this game: right teams, tip within 6 hours."""
    for g in (lineups or {}).get("games") or []:
        if {(g.get("home") or {}).get("abbr"), (g.get("away") or {}).get("abbr")} != {home, away} or not g.get("tip"):
            continue
        t, s = (datetime.fromisoformat(x.replace("Z", "+00:00")) for x in (g["tip"], start))
        if abs(t - s) <= timedelta(hours=6):
            return g
    return None


def _team_news(side):
    """(ruled out names, in-doubt names) for one team, without the two-way / G League noise."""
    out, doubt = [], []
    for x in (side or {}).get("injuries") or []:
        if "gleague" in str(x.get("d", "")).lower().replace(" ", "").replace("-", "")[:12]:
            continue
        if x.get("s") == "Out":
            out.append(x["n"])
        elif x.get("s") in SHORT:
            doubt.append(f"{x['n']} ({SHORT[x['s']]})")
    return out, doubt


def _names(xs, n=5):
    return ", ".join(xs[:n]) + (f" +{len(xs) - n} more" if len(xs) > n else "")


def card(data, it, lineups=None):
    mk, pt, side = it["mk"].replace("_alternate", ""), it.get("point"), it.get("side")
    if not it.get("desc") or not isinstance(pt, (int, float)) or side not in ("Over", "Under"):
        return None   # game markets: no player numbers to show
    ev = next((e for sec in ("props", "odds") for e in ((data.get(sec) or {}).get("events") or []) if e["id"] == it["ev"]), None)
    if not ev:
        return None
    sk, all_stats = ev.get("sport_key"), data.get("stats") or {}
    stats = all_stats.get({"basketball_nba": "nba", "basketball_nbl": "nbl", "americanfootball_nfl": "nfl"}.get(sk, "")) or {}
    nfl = sk == "americanfootball_nfl"
    p = (stats.get("players") or {}).get((stats.get("by") or {}).get(it["desc"], ""))
    ST = hot.NFL_STAT if nfl else hot.STAT
    if not p or mk not in ST:
        return None
    label, f = ST[mk]
    teams = stats.get("teams") or {}
    home, away = teams.get(ev["home_team"]), teams.get(ev["away_team"])
    # tonight's own game never counts (its box score can land while the panel's still open)
    before = (datetime.fromisoformat(it["start"].replace("Z", "+00:00")) - timedelta(hours=9)).date().isoformat() \
        if sk != "basketball_nbl" else it["start"][:10]
    raw = [g for g in p.get("g", []) if g[3] > 0 and g[0] < before]
    gs, moved = hot.team_games(p, raw, home, away, sk)
    gs = hot.clean_games(gs, sk, p.get("pos"))
    if len(gs) < 3:
        return None
    team = p.get("team")
    opp = next((a for a in (home, away) if a and a != team), None)
    _LG["nfl"] = nfl
    hit = lambda v: v < pt if side == "Under" else v > pt
    L = []

    # ---- game log ----
    rows, parts = [], (NFL_PARTS if nfl else PARTS).get(mk, ())
    ow = min(9, max(len(str(g[1])) for g in gs[:SHOW]))
    for g in gs[:SHOW]:
        v = f(g)
        rows.append(f"{_day(g[0])} {'@' if g[2] == '@' else 'v'}{str(g[1])[:ow]:<{ow}} "
                    + ("" if nfl else f"{round(g[3]):>2}m ") + "".join(f"{g[i]:>2}{n} " for n, i in parts)
                    + f"{v:>3g} " + ("✅" if hit(v) else "➖" if v == pt else "❌"))
    L.append(f"**Last {len(rows)}{' with his new team' if moved else ''}** · {label}, {side} {pt:g}\n```\n" + "\n".join(rows) + "\n```")

    # ---- hit rates + spread ----
    vals = [f(g) for g in gs]
    rate = lambda n: f"{sum(map(hit, vals[:n]))}/{len(vals[:n])}"
    cuts = [n for n in (5, 10, 15) if n < len(vals)]
    L.append(f"🎯 **{side} {pt:g}:** " + " · ".join([f"last {n} {rate(n)}" for n in cuts]
                                                   + [f"all {len(vals)}{' here' if moved else ' this season'} {rate(len(vals))}"]))
    w = vals[:15]
    near = sum(1 for v in w if abs(v - pt) <= 1)
    L.append(f"📊 **Last {len(w)}:** avg {_avg(w):.1f} · median {median(w):g} · low {min(w):g} · high {max(w):g}"
             + (f" · {near} within 1 of the line" if near and not nfl else ""))
    ha = [(n, [f(g) for g in gs if (g[2] == "@") == aw]) for n, aw in (("Home", False), ("Away", True))]
    if all(len(x) >= 2 for _, x in ha):
        L.append("🏟 " + " · ".join(f"**{n}:** {_avg(x):.1f} ({sum(map(hit, x))}/{len(x)})" for n, x in ha)
                 + (f" · {'home' if team == home else 'away'} this time" if team in (home, away) else ""))

    # ---- minutes: what he plays, and what he'd need to get there ----
    if not nfl:
        mins = [g[3] for g in gs[:15]]
        s = f"⏱ **Minutes:** last 3 avg {_avg(mins[:3]):.0f}, last {len(mins)} avg {_avg(mins):.0f}"
        per = sum(w) / sum(mins)
        if per > 0:
            need = pt / per
            s += (f". At his usual rate he gets to {pt:g} in about {need:.0f} min" if need <= 48
                  else f". At his usual rate he'd need more than a full game to get to {pt:g}")
        L.append(s)

    # ---- matchup ----
    m = []
    if sk == "basketball_nba" and opp and all_stats.get("ctx"):
        pos = next((x[3] for x in ((stats.get("ids") or {}).get("map") or {}).values() if len(x) > 3 and x[0] == p.get("id")), None)
        mu = matchups.matchup(all_stats["ctx"], opp, pos, mk)
        if mu:
            most = mu["rank"] <= mu["of"] / 2
            r = mu["rank"] if most else mu["of"] + 1 - mu["rank"]
            m.append(f"{_the(opp)} allow the {_ord(r) + '-' if r > 1 else ''}{'most' if most else 'fewest'} to {POS[mu['pos']]} ({mu['pct']:+d}% v average)")
        pc = matchups.pace(all_stats["ctx"], team, opp)
        if pc is not None:
            m.append(f"pace {pc:+.0f}%" if abs(pc) >= 1 else "average pace")
    if nfl and opp:
        c = hot.nfl_ctx(stats.get("players") or {}, p, gs, mk, f, opp) or {}
        if c.get("def"):
            d = c["def"]
            m.append(f"{_the(opp)} allow {d['avg']:g} a game to {d['pos']}s, {_ord(d['rank'])}-most of {d['of']}")
        if c.get("use"):
            u = c["use"]
            m.append(f"{u['l3']:g} {u['what']} a game last 3, {u['season']:g} season")
    meet = ([g for g in raw if g[1] == opp] + [g for g in p.get("p", []) if g[1] == opp and g[3] > 0])[:3] if opp else []
    if meet:
        # flag games he played for another team: a different role, so not like for like
        old = lambda g: f" with {g[-1]}" if sk == "basketball_nba" and isinstance(g[-1], str) and g[-1] and g[-1] != team else ""
        m.append("last v them: " + ", ".join(f"{f(g):g}" + ("" if nfl else f" ({round(g[3])}m{old(g)})") for g in meet))
    if m:
        t = " · ".join(m)
        L.append("🛡 **Matchup:** " + t[:1].upper() + t[1:])

    # ---- who's missing, and what he does without them ----
    g = _game(lineups, home, away, it["start"]) if sk == "basketball_nba" else None
    if g:
        mine, theirs = (g["home"], g["away"]) if team == home else (g["away"], g["home"])
        me = injuries.key(p.get("n"))
        if mine.get("starters"):
            st = me in {injuries.key(x.get("n")) for x in mine["starters"]}
            L.append(f"👤 **Role:** {'confirmed' if mine.get('status') == 'confirmed' else 'projected'} "
                     + ("starter" if st else "off the bench"))
        out, _ = _team_news(mine)
        for who, sd in ((team, mine), (opp, theirs)):
            o, q = _team_news(sd)
            o, q = [x for x in o if injuries.key(x) != me], [x for x in q if not injuries.key(x).startswith(me)]
            if o or q:
                L.append(f"🚑 **{who}:** " + " · ".join(x for x in ("out: " + _names(o) if o else "", "in doubt: " + _names(q) if q else "") if x))
        keyed = {injuries.key(x.get("n")): x for x in stats["players"].values()}
        best = None
        for n in out:   # the biggest-minutes teammate out that we've got logs for
            mate = keyed.get(injuries.key(n))
            tg = [x for x in (mate or {}).get("g", []) if x[3] > 0 and x[-1] == team]
            if not tg or n == p.get("n"):
                continue
            played, upto = {x[0] for x in tg}, str(mate.get("f", ""))[:10]
            known = [x for x in gs if x[0] < upto]   # his log may be older than tonight's: don't guess past it
            wo, wi = ([f(x) for x in known if (x[0] in played) == b] for b in (False, True))
            am = _avg([x[3] for x in tg])
            if am >= 20 and len(wo) >= 3 and len(wi) >= 2 and (best is None or am > best[0]):
                best = (am, n, wo, wi)
        if best:
            _, n, wo, wi = best
            L.append(f"↔️ **Without {n}:** {_avg(wo):.1f} a game ({sum(map(hit, wo))}/{len(wo)}), with him {_avg(wi):.1f} ({sum(map(hit, wi))}/{len(wi)})")

    # ---- price: what it needs v what it's worth, and where the fair price came from ----
    px, fair = float(it["price"]), it.get("fair")
    s = f"💰 **${px:.2f}** needs to land {100 / px:.0f}% of the time"
    if fair:
        s += f" · fair price has it at {100 / float(fair):.0f}%"
    L.append(s)
    ser = ((((data.get("history") or {}).get("events") or {}).get(ev["id"]) or {}).get("px") or {}).get(f"{mk}|{it['desc']}") or []
    sharp = [x for x in (snap.get(side) for _, snap in ser) if x and len(x) > 3 and x[1] and x[3] in ("pin", "fd")]
    if len(sharp) >= 2:
        a, z = next(x for x in sharp if x[3] == sharp[-1][3]), sharp[-1]
        if a is not z and (a[0] != z[0] or abs(a[1] - z[1]) >= 0.02):
            show = lambda x: f"{side} {x[0]:g} ${x[1]:.2f}"
            L.append(f"📉 **{'Pinnacle' if z[3] == 'pin' else 'FanDuel'} fair price:** opened {show(a)}, now {show(z)}")
    return {"title": f"🔎 The numbers · {p.get('n') or it['desc']}", "description": "\n".join(L)[:3500], "color": BLUE}
