"""Devil's advocate: argues AGAINST each value alert, so every pick has to survive a second look.

For every alert value_alerts.py sends, case(p, record) goes through the same numbers the model used and pulls out
everything that cuts against the bet: the market disagreeing with us, a lone outlier price, a thin cushion over the
line, form or minutes trending down, a bad matchup, an injury tag, a small sample, a guessed fair price, and how this
league + market type has actually gone in the bet log. Each point carries a weight; the total is the "case against".

Flag only: it never blocks an alert. It's posted as a thread under the alert in Discord (discord_post.alert), and its
score is saved on the bet log row ("da"), so bet_log.py can show how picks went by how strong the case against was.
If strong-case picks keep losing and weak-case picks keep winning, it's earned a veto; if not, ignore it.

Optional env: DEVIL_BOT_TOKEN, a second Discord bot's token, so the thread posts under its own name/avatar.
Optional env: GEMINI_API_KEY (Google AI Studio key) adds a second opinion from Gemini under the rule-based points.
It only sees the same numbers (no web, no news), so it can't make up injuries. Its verdict is saved on the bet log
row ("dai") so it gets graded separately. GEMINI_MODEL picks the model (default gemini-flash-latest).
news(p): the late news check, a live Google search through Gemini for scratches, minutes limits and role changes
the stats can't see yet. value_alerts.py runs it on the bigger player-prop alerts only (it costs search quota).
"""
import json, math, os

STRONG, SOME = 4, 2   # score -> "strong" (4+), "some" (2-3), "weak" (0-1)


def level(score):
    return "strong" if score >= STRONG else "some" if score >= SOME else "weak"


def _rate(x):
    return x[0] / x[1] if x and x[1] else None


def _median(xs):
    xs = sorted(xs)
    if not xs:
        return None
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


def _prop(v, side, pts):
    """Points against a player prop, from its Hot stats item."""
    over = side == "Over"
    pt, avg, stat = v.get("point"), v.get("avg"), str(v.get("stat") or "").lower()
    games = v.get("games") or []
    vals = [g[3] for g in games if g[3] is not None]

    # 1. the market vs us: most of our edge is form the bookies can see too
    prob, mkt = v.get("prob"), v.get("mkt")
    if prob and mkt and prob - mkt >= 0.08:
        sharp = v.get("msrc") in ("pin", "fd")
        who = {"pin": "Pinnacle", "fd": "FanDuel"}.get(v.get("msrc"), "The market")
        pts.append((2 if sharp else 1, f"{who} has this at {100 * mkt:.0f}%, we've got "
                                       f"{100 * prob:.0f}%. That gap is mostly his form, and the bookies see the same box scores"))
    if v.get("msrc") == "one":
        pts.append((1, "No Unders priced on this one, so our 'fair' price is a guess off the Over ladder, not a real two-way market"))

    # 2. one bookie way out on its own = often a stale line about to move, or one that gets limited
    prices = list((v.get("prices") or {}).values())
    med = _median(prices)
    sharp_fair = v.get("msrc") in ("pin", "fd")
    if med and v.get("price") and len(prices) >= 3:
        gap = v["price"] / med - 1
        if gap >= 0.08 and sharp_fair:
            pass   # one book long against a sharp fair price is the bet itself (a slow book): get on, not a red flag
        elif gap >= 0.08:
            pts.append((2 if gap >= 0.12 else 1, f"Only {v.get('book')} is at ${v['price']:.2f}, most books are ${med:.2f}. "
                                                  f"Lone outliers usually get pulled into line fast"))
        elif len(prices) <= 3:
            pts.append((1, f"Only {len(prices)} bookies even have this line, thin market"))

    # 3. thin cushion: the average barely clears the line, and a few clears were by a hair
    if pt is not None and avg is not None and pt > 0:
        cushion = (avg - pt) / max(pt, 1) if over else (pt - avg) / max(pt, 1)
        if cushion < 0.05:
            pts.append((2 if cushion < 0 else 1, f"He's averaging {avg} on a {pt} line, barely any cushion"
                                                  if cushion >= 0 else f"He's averaging {avg}, that's the wrong side of {pt}"))
        close = [x for x in vals if abs(x - pt) <= max(0.5, 0.08 * pt)]   # cleared or missed it by one (or ~8% on big lines)
        if len(vals) >= 6 and len(close) >= 0.6 * len(vals):
            pts.append((1, f"{len(close)} of his last {len(vals)} landed within a whisker of the line, coin-flip territory"))

    # 4. trending the wrong way
    l5, l10 = _rate(v.get("l5")), _rate(v.get("l10"))
    if l5 is not None and l10 is not None and l5 <= l10 - 0.2:
        pts.append((1, f"Cooling off: {v['l5'][0]}/{v['l5'][1]} last 5 vs {v['l10'][0]}/{v['l10'][1]} last 15"))
    if len(vals) >= 6 and pt is not None:
        last3 = vals[:3]
        if (over and all(x <= pt for x in last3)) or (not over and all(x >= pt for x in last3)):
            pts.append((2, f"Missed it the last 3 straight ({', '.join(str(x) for x in last3)})"))

    # 5. workload (minutes for basketball; skip NFL, its logs have no minutes)
    mins = [g[4] for g in games if len(g) > 4 and g[4]]
    if len(mins) >= 6:
        r3, r10 = sum(mins[:3]) / 3, sum(mins) / len(mins)
        if over and r3 < r10 * 0.9:
            pts.append((1, f"Minutes are dropping: {r3:.0f} a game over his last 3 vs {r10:.0f} over {len(mins)}"))
        elif not over and r3 > r10 * 1.1:
            pts.append((2, f"Minutes are climbing: {r3:.0f} a game over his last 3 vs {r10:.0f} over {len(mins)}, "
                           f"and the under record was built on the lighter games"))
    cb = v.get("comeback")
    if cb:
        pts.append((3 if not over else 1, f"Only {cb['g']} game{'s' if cb['g'] > 1 else ''} back from {cb['out']} days out, "
                                          f"on {cb['now']:.0f} {cb.get('what', 'min')} vs {cb['pre']:.0f} before. "
                                          + ("His workload's about to go up, bad news for an Under" if not over
                                             else "Could still be on a limited workload")))
    np = (v.get("nfl") or {}).get("proj") or {}
    proj, mean = v.get("proj") or {}, v.get("mean", np.get("mean"))
    if mean is not None and pt is not None and ((over and mean < pt) or (not over and mean > pt)):
        pts.append((2, f"Our own {'workload' if np else 'minutes'} x rate projection has him at {mean} for tonight, {'under' if over else 'over'} the {pt}"))
    elif proj.get("min") and mins and proj["min"] < sum(mins) / len(mins) * 0.9:
        pts.append((1, f"Projected for ~{proj['min']:.0f} minutes, less than he's been playing"))

    # 6. matchup (pct = what the opponent allows his position for this stat vs league average)
    nfl = v.get("nfl") or {}
    mu = v.get("mu") or nfl.get("def") or {}
    if mu.get("pct") is not None and ((over and mu["pct"] <= -8) or (not over and mu["pct"] >= 8)):
        pts.append((1, f"{v.get('opp') or 'The opponent'} {'gives up less' if over else 'gives up more'} than most to his position "
                       f"for {stat} ({mu['pct']:+.0f}% vs league avg)"))
    vs = v.get("vs")
    if vs and vs[1] >= 2 and _rate(vs) < 0.5:
        pts.append((1, f"Only {vs[0]}/{vs[1]} against {v.get('opp')} this season"))
    use = nfl.get("use") or {}
    if use.get("season") and use.get("l3") is not None and use["l3"] < use["season"] * 0.85 and over:
        pts.append((1, f"Workload's down: {use['l3']} {use.get('what', '')} a game over his last 3 vs {use['season']} on the season"))
    gm = nfl.get("gm") or {}
    if gm.get("tt") is not None and gm["tt"] < 19 and over:
        pts.append((1, f"His team's only implied for ~{gm['tt']:.0f} points tonight, not a lot of offence to go round"))

    # 7. availability and sample size
    if v.get("inj") in ("Q", "GTD"):
        pts.append((2, f"He's listed {v['inj']}. If he plays hurt or on a limit, the form means nothing"))
    elif v.get("inj") == "Bench":
        pts.append((2, "Coming off the bench tonight, a smaller role than the games behind this"))
    season = v.get("season") or [0, 0]
    l10s = v.get("l10") or [0, 0]
    if season[1] and season[1] < 8:
        pts.append((1, f"Only {season[1]} games of data this season, small sample"))
    elif not season[1] and l10s[1] and l10s[1] < 10:
        pts.append((1, f"The form's only {l10s[1]} games deep, small sample"))
    bk = v.get("back")
    if bk:
        pts.append((2, f"{bk['n']} could be back tonight, and he missed {bk['missed']} of the {bk['of']} games this form comes from"))
    wo = v.get("wo")
    if wo and wo.get("g", 99) < 5:
        pts.append((1, f"The with/without bump is built on just {wo['g']} games without {wo['n'].split()[-1]}"))
    if v.get("moved"):
        pts.append((1, "He's changed teams this season, older games came in a different role"))
    rl = v.get("role")
    if rl and rl.get("g", 99) < 10:
        pts.append((1, f"His role changed {rl['g']} games ago ({rl['from']:.0f} to {rl['to']:.0f} {rl.get('what') or 'min'}), "
                       f"so the form only rests on those {rl['g']} games"))


def _game(o, pts):
    """Points against a game-market overlay (picks.json)."""
    src = str(o.get("fair_src") or "")
    if src not in ("pin", "fd", "betfair"):
        pts.append((1, "Fair price is the Aussie bookies' consensus, not a sharp book. Consensus can be wrong together"))
    if (o.get("edge_pct") or 0) >= 10:
        pts.append((2, f"A {o['edge_pct']:.0f}% edge on a main market is huge. Usually that's a stale price or news we haven't seen"))
    if not o.get("model"):
        pts.append((1, "Betfair's model has no rating on this one, so nothing independent backs it"))
    f = o.get("form")
    if f and f[1] and f[0] / f[1] < 0.7:
        pts.append((1, f"Form only backs it {f[0]}/{f[1]}"))


def _record(p, record, pts, bucket_name):
    """How this league + market type has actually gone in the bet log."""
    for g in (record or {}).get("groups") or []:
        if g.get("name") != bucket_name:
            continue
        if (g.get("clv_n") or 0) >= 20 and (g.get("clv") or 0) < 0:
            pts.append((2, f"{bucket_name}s have lost to the closing price on average ({g['clv']:+.1f}% CLV over {g['clv_n']})"))
        elif (g.get("w") or 0) + (g.get("l") or 0) >= 20 and (g.get("roi") or 0) < -10:
            pts.append((1, f"{bucket_name}s are {g['w']}-{g['l']} ({g['roi']:+.0f}% ROI) so far"))
        elif (g.get("n") or 0) < 15:
            pts.append((1, f"We've only sent {g.get('n') or 0} {bucket_name}s so far, the model's untested here"))
        return


def case(p, record=None, bucket_name=None):
    """{"score", "level", "points": [text, ...]} against one alert dict from value_alerts.collect()."""
    pts = []
    src = p.get("src_item") or {}
    side = (p.get("log") or {}).get("side") or "Over"
    try:
        if p.get("key", "").startswith("hot|"):
            _prop(src, side, pts)
        elif p.get("key", "").startswith("ov|") and src.get("desc") and src.get("prop"):
            _prop(src["prop"], side, pts)   # player prop overlay: judge it like one (it was getting the game-market checks)
        elif p.get("key", "").startswith("ov|"):
            _game(src, pts)
        if bucket_name:
            _record(p, record, pts, bucket_name)
    except Exception as e:   # never stop an alert over this
        print(f"::warning::devil's advocate: {type(e).__name__} {e}")
    pts.sort(key=lambda x: -x[0])
    score = sum(w for w, _ in pts)
    return {"score": score, "level": level(score), "points": [t for _, t in pts]}


HEAD = {"strong": "💪 Strong case against", "some": "🤏 Some case against", "weak": "🙂 Not much against it"}
_DROP = {"prices", "ev", "mk", "desc", "sk", "why", "ctx"}   # bulky or not useful to it


def _gem():
    import importlib, sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    return importlib.import_module("gemini")


def gemini(p, d):
    """Gemini's case against this alert: {"level", "points", "model"}, or None (no key, or the call failed).
    Fed only the alert's own numbers plus the rule-based points, and told to add what those missed."""
    g = _gem()
    if not g.enabled():
        return None
    src = {k: v for k, v in (p.get("src_item") or {}).items() if k not in _DROP}
    prices = (p.get("src_item") or {}).get("prices") or {}
    bet = {"bet": p.get("sel"), "side": (p.get("log") or {}).get("side"), "price": p.get("price"), "book": p.get("book"),
           "our_edge_pct": p.get("edge"), "other_bookie_prices": dict(list(prices.items())[:8]), "data": src}
    prompt = (
        "You're the devil's advocate for a sports betting tips service. Our model flagged the bet below as value. "
        "Argue AGAINST it as hard as the numbers honestly allow.\n"
        "Rules: use ONLY the data given (plus the news check below, if there is one). Don't invent injuries, news, "
        "quotes or stats that aren't in it. "
        "'l10' is his hit rate over the last 15 games, 'l5' last 5, 'vs' vs tonight's opponent, 'games' the game log "
        "(newest first: date, opp, home/away, stat, minutes), 'mkt' the market's chance, 'prob' ours. 'mates' = main "
        "teammates out or in doubt tonight; its 'wo' is this bet's [hits, games] without them.\n"
        "Our rule-based checks already raised these, so don't repeat them, find what they missed:\n"
        + "\n".join(f"- {t}" for t in d.get("points") or ["(nothing)"])
        + (f"\n\nLate news check (Google search): {d['news']['status']}: " + " ".join(d["news"]["points"])
           if d.get("news") else "") +
        "\n\nAfter arguing against it, make the call a sharp punter would: BACK it or PASS. Don't just pass "
        "everything: most of our alerts should be backable, so pass only when the case against is real, "
        "not because there's some risk (every bet has some).\n"
        "Hard rules for the call (these are real ways we've lost):\n"
        "- If you'd describe the edge as small AND the data as thin, sparse or unreliable, that's a PASS, not a BACK. "
        "A small edge only holds up on solid data.\n"
        "- An Under (or Over) whose record leans on games he left hurt, games on a minutes limit, or games just after "
        "coming back from a stint out is a PASS: those numbers won't repeat. Check the minutes in 'games' and any "
        "'comeback' field.\n"
        "- For an Under, minutes trending up (or a bigger role tonight) is a real case against; for an Over, minutes "
        "trending down is.\n"
        "- A news check saying he's out, or that his role/minutes are going UP for an Under (DOWN for an Over), is a PASS.\n"
        "Reply as JSON: {\"level\": \"strong\"|\"some\"|\"weak\", \"points\": [up to 3 short sentences, "
        "casual Aussie punter voice, no emojis], \"verdict\": \"back\"|\"pass\", \"why\": one short sentence "
        "on the call}. 'strong' = a real case against, 'weak' = it holds up.\n\n"
        + json.dumps(bet, default=str))
    out = g.ask(prompt, json_out=True, max_tokens=600, label="devil's advocate")
    lvl = str((out or {}).get("level", "")).lower()
    if lvl not in HEAD:
        d["ai_err"] = g.last_error or "unreadable reply"   # thread() shows it, so a skip isn't silent
        return None
    vd = str(out.get("verdict", "")).lower()
    return {"level": lvl, "points": [str(t).strip() for t in out.get("points") or [] if str(t).strip()][:3], "model": g.MODEL,
            "verdict": vd if vd in ("back", "pass") else None, "why": str(out.get("why") or "").strip()}


VERDICT = {"back": "✅ BACK", "pass": "❌ PASS"}


def _claude():
    import importlib, sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    return importlib.import_module("claude_ai")


def _bet(p):
    src = {k: v for k, v in (p.get("src_item") or {}).items() if k not in _DROP}
    prices = (p.get("src_item") or {}).get("prices") or {}
    return {"bet": p.get("sel"), "side": (p.get("log") or {}).get("side"), "price": p.get("price"), "book": p.get("book"),
            "our_edge_pct": p.get("edge"), "other_bookie_prices": dict(list(prices.items())[:8]), "data": src}


def debate(p, d):
    """Claude argues with Gemini's call, then Gemini gets one reply to hold or change it.
    {"claude": {"verdict", "why", "points"}, "reply": {"verdict", "text"} or None, "final": "back"|"pass"|"split"}
    or None (no Anthropic key, no Gemini call to argue with, or the call failed). Flag only, like the rest."""
    ai = d.get("ai") or {}
    c = _claude()
    if not c.enabled() or ai.get("verdict") not in ("back", "pass"):
        if c.enabled() and not ai:
            d["debate_err"] = "no Gemini call to argue with"
        return None
    other = "back it" if ai["verdict"] == "pass" else "pass on it"
    news = (f"\nLate news check (Google search): {d['news']['status']}: " + " ".join(d["news"]["points"])
            if d.get("news") else "")
    prompt = (
        "You're in a two-AI debate for a sports betting tips service. Our model flagged the bet below as value. "
        f"Gemini has already reviewed it and said {ai['verdict'].upper()}"
        + (f" ({ai['why']})" if ai.get("why") else "") + ". Its points:\n"
        + "\n".join(f"- {t}" for t in ai.get("points") or ["(none)"])
        + "\n\nRule-based checks against the bet:\n" + "\n".join(f"- {t}" for t in d.get("points") or ["(nothing)"])
        + news +
        f"\n\nYour job: argue with Gemini. Make the strongest honest case to {other}, and check Gemini's points "
        "against the data: call out anything it got wrong, overstated or left out. Use ONLY the data given; don't "
        "invent injuries, news or stats. 'l10' is the hit rate over the last 15 games, 'l5' last 5, 'vs' vs tonight's "
        "opponent, 'games' the game log (newest first: date, opp, home/away, stat, minutes), 'mkt' the market's "
        "chance, 'prob' ours, 'msrc' the sharp book the fair price came from, 'mates' main teammates out or in doubt "
        "tonight (its 'wo' = this bet's [hits, games] without them).\n"
        "Judge this bet on its own data. Don't lean BACK or PASS by default, and don't pass an Over just because "
        "it's an Over.\n"
        "Then give YOUR honest call, BACK or PASS. If Gemini's case really is right, you can agree, but say why.\n"
        "Reply as JSON: {\"points\": [up to 3 short sentences, casual Aussie punter voice, no emojis, aimed at "
        "Gemini's argument], \"verdict\": \"back\"|\"pass\", \"why\": one short sentence on your call}\n\n"
        + json.dumps(_bet(p), default=str))
    out = c.ask(prompt, json_out=True, max_tokens=1500, label="debate")
    vd = str((out or {}).get("verdict", "")).lower()
    if vd not in ("back", "pass"):
        d["debate_err"] = c.last_error or "unreadable reply"
        return None
    cl = {"verdict": vd, "why": str(out.get("why") or "").strip(), "model": c.MODEL,
          "points": [str(t).strip() for t in out.get("points") or [] if str(t).strip()][:3]}

    # Gemini's right of reply: hold or change its call (one more Gemini call, off with DEBATE_REPLY=0)
    rep = None
    g = _gem()
    if os.environ.get("DEBATE_REPLY", "1") == "1" and g.enabled():
        r = g.ask(
            f"You reviewed this bet and said {ai['verdict'].upper()}: " + " ".join(ai.get("points") or []) +
            f"\nClaude pushed back and says {vd.upper()}: " + " ".join(cl["points"]) + (f" ({cl['why']})" if cl["why"] else "") +
            "\nUsing ONLY the data below, reply to Claude in one or two short sentences (casual Aussie punter voice, "
            "no emojis). Change your call only if its points are actually right; don't fold just to agree.\n"
            "Reply as JSON: {\"text\": your reply, \"verdict\": \"back\"|\"pass\"}\n\n" + json.dumps(_bet(p), default=str),
            json_out=True, max_tokens=300, label="debate reply")
        rv = str((r or {}).get("verdict", "")).lower()
        if rv in ("back", "pass"):
            rep = {"verdict": rv, "text": str(r.get("text") or "").strip()}
    gfinal = (rep or {}).get("verdict") or ai["verdict"]
    return {"claude": cl, "reply": rep, "final": vd if vd == gfinal else "split"}


FINAL = {"back": "✅ Both say BACK", "pass": "❌ Both say PASS", "split": "🤷 Split call"}


NEWS = {"clear": "✅ Nothing worrying", "warning": "⚠️ Worth a look", "out": "🚫 Reported out"}


def news(p):
    """Late news check: a live Google search (through Gemini) for anything since the stats were taken that the
    numbers can't see, e.g. ruled out, a minutes limit, a late change to the starting five.
    {"status": "clear"|"warning"|"out", "points", "sources": [(title, url)]} or None."""
    g = _gem()
    src = p.get("src_item") or {}
    player = src.get("player") or src.get("desc")   # overlays (picks.py) carry the name as desc
    side = (p.get("log") or {}).get("side") or src.get("side") or ""
    if not g.enabled() or not player:
        return None
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    prompt = (
        f"It's {now}. Search the latest news for {player} ({src.get('team') or ''}, {src.get('lg') or src.get('sport') or ''}) ahead of "
        f"{src.get('game') or 'his next game'} starting {src.get('start') or 'soon'}. We're about to tip: "
        f"{p.get('sel')}.\n"
        f"Our data says his injury tag is: {src.get('inj') or 'none listed'}.\n"
        "Look ONLY for news from the last 48 hours that would change this bet: ruled out or doubtful, a minutes "
        "restriction (added OR lifted), moved to the bench or into the starting lineup, rest, a trade, a return from "
        "injury, or a key teammate's status.\n"
        + (f"This is an {side.upper()} bet, so news that should push his minutes, usage or numbers "
           f"{'UP (a minutes limit lifted, a teammate ruled out, a move into the starting five, ramping up after an injury)' if side == 'Under' else 'DOWN (a minutes limit, a teammate back, a move to the bench)'} "
           "counts as a 'warning' too.\n" if side in ("Over", "Under") else "") +
        "Only report what a source actually says. If you find nothing relevant, say so; don't guess.\n"
        "Reply as JSON only: {\"status\": \"clear\"|\"warning\"|\"out\", \"points\": [up to 3 short sentences, "
        "each naming where it came from]}. 'out' = a source says he won't play, 'warning' = something that could cut "
        "his role, 'clear' = nothing found that matters.")
    out = g.ask(prompt, json_out=True, search=True, max_tokens=500, label="news check")
    st = str((out or {}).get("status", "")).lower()
    if st not in NEWS:
        return None
    return {"status": st, "points": [str(t).strip() for t in out.get("points") or [] if str(t).strip()][:3],
            "sources": g.sources()[:3]}


def race(p):
    """Gemini reads a racing value alert: a live Google search of the form guide for the runner and race (recent
    starts, track/distance, barrier or box, track condition, scratchings, gear, jockey changes), then BACK or PASS
    at the alerted price. {"verdict", "why", "points", "sources"} or None."""
    g = _gem()
    if not g.enabled():
        return None
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    kind = "greyhound" if p.get("emoji") == "🐕" else "horse"
    prompt = (
        f"It's {now}. Australian {kind} racing: {p.get('game')} (jumps {p.get('start') or 'soon'}). Our model likes "
        f"{p.get('sel')} at ${p.get('price')} on Betfair; Betfair's data scientists' model {p.get('sub') or ''}.\n"
        "Search the latest form guide and race news for this runner and race: last few starts, record at this track "
        "and distance, barrier/box, today's track condition, class change, gear or jockey changes, scratchings, and "
        "who the main danger is. Only state what a source says; don't guess.\n"
        "Then make the call a sharp punter would at this price: BACK or PASS. Don't pass everything: pass only when "
        "the form gives a real reason, not just because it can lose. If you can't find this runner's form, the "
        "verdict is \"noread\" (no info isn't a reason against).\n"
        "Reply as JSON only: {\"verdict\": \"back\"|\"pass\"|\"noread\", \"why\": one short sentence, "
        "\"points\": [up to 3 short form notes, casual Aussie punter voice, no emojis]}")
    out = g.ask(prompt, json_out=True, search=True, max_tokens=500, label="racing read")
    vd = str((out or {}).get("verdict", "")).lower()
    if vd not in ("back", "pass"):   # "noread" (no form found) or junk: no call, nothing on the alert
        return None
    return {"verdict": vd, "why": str(out.get("why") or "").strip(),
            "points": [str(t).strip() for t in out.get("points") or [] if str(t).strip()][:3], "sources": g.sources()[:3]}


def thread(d, sel):
    """(thread name, message lines) for the Discord thread."""
    lines = [f"**🧐 Devil's advocate · {HEAD[d['level']]}** ({d['score']})"]
    if d["points"]:
        lines += [f"• {t}" for t in d["points"][:7]]
    else:
        lines.append("Went through the numbers and couldn't find much against this one.")
    ai = d.get("ai")
    if ai:
        lines += ["", f"**🤖 Gemini's take · {HEAD[ai['level']]}**"]
        lines += [f"• {t}" for t in ai["points"]] or ["Nothing extra to add."]
        if ai.get("verdict"):
            lines.append(f"**🤖 Gemini says: {VERDICT[ai['verdict']]}**" + (f" · {ai['why']}" if ai.get("why") else ""))
    elif d.get("ai_err"):
        lines += ["", f"-# 🤖 Gemini unavailable for this one ({d['ai_err']})"]
    db = d.get("debate")
    if db:
        cl = db["claude"]
        lines += ["", "**🧠 Claude argues back**"]
        lines += [f"• {t}" for t in cl["points"]] or ["Nothing to add."]
        lines.append(f"**🧠 Claude says: {VERDICT[cl['verdict']]}**" + (f" · {cl['why']}" if cl.get("why") else ""))
        rp = db.get("reply")
        if rp:
            changed = rp["verdict"] != ai["verdict"]
            lines += ["", f"**🤖 Gemini replies · {'changes to' if changed else 'sticks with'} {VERDICT[rp['verdict']]}**"]
            if rp.get("text"):
                lines.append(f"• {rp['text']}")
        lines += ["", f"**⚖️ Final: {FINAL[db['final']]}**"]
    elif d.get("debate_err"):
        lines += ["", f"-# 🧠 Claude debate skipped ({d['debate_err']})"]
    nw = d.get("news")
    if nw:
        lines += ["", f"**📰 Late news check · {NEWS[nw['status']]}**"]
        lines += [f"• {t}" for t in nw["points"]] or ["Searched the latest news, nothing that changes this."]
        if nw.get("sources"):
            lines.append("-# " + " · ".join(f"[{(t or 'source')[:40]}](<{u}>)" for t, u in nw["sources"]))
    lines.append("-# Flag only, the pick still stands. Tracking whether the case against is worth listening to.")
    name = f"🧐 Devil's advocate · {sel}"
    return name[:95], lines
