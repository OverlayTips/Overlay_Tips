"""Live prices on the Discord alerts: every alert the tracker posts gets a "Live prices" panel (an embed on the same
message, so the write-up isn't touched) that's edited after every odds update until the game starts. It shows every
bookie's current price on that exact selection (player, market, side, line), how each moved since the alert, and
whether it's still value against the fair price we alerted on. At the start it locks: "Closed at the start".

Player props also get a second embed, "The numbers" (detail.py): game log, hit rates, minutes, matchup, injuries.

value_alerts.py records each posted alert message (live_msgs.json, encrypted with ODDS_ALERTS_KEY, since the branch is
public and these are members' bets); this script reads the fresh odds (data.json, same as bet_log.py) and edits them.
Run right after value_alerts.py in the odds workflow (every 5 min daytime, 15 overnight; props re-pull every 30 min).

Env: ODDS_ALERTS_KEY, ODDS_PAGE_PASSWORD (read data.json), DISCORD_BOT_TOKEN, DISCORD_GUILD_ID, OUT (default odds-data).
"""
import hashlib, json, os, sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import discord_post

OUT = os.environ.get("OUT", "odds-data")
PATH = os.path.join(OUT, "live_msgs.json")
KEY = os.environ.get("ODDS_ALERTS_KEY", "").strip()
MEL = ZoneInfo("Australia/Melbourne")
MAX_BOOKS = 10
GREEN, RED, GREY = 0x2ECC71, 0xE74C3C, 0x95A5A6


def _parse(iso):
    return datetime.fromisoformat(str(iso).replace("Z", "+00:00"))


def load():
    if not KEY:
        return []
    try:
        import picks
        with open(PATH) as f:
            return picks.decrypt_with_key(json.load(f), KEY) or []
    except FileNotFoundError:
        return []
    except Exception as e:
        print(f"::warning::live prices: couldn't read {PATH}: {e}")
        return []


def save(items):
    import picks
    with open(PATH, "w") as f:
        json.dump(picks.encrypt_with_key(items, KEY), f)


def add(p, msgs):
    """Called by value_alerts.py after an alert is posted: remember its Discord messages for live price edits."""
    lg = p.get("log") or {}
    if not (KEY and msgs and lg.get("ev") and lg.get("mk") and lg.get("side") and p.get("start")):
        return
    extra = {}
    try:   # what the AIs said, for the image card (alert_card.py)
        import alert_card, value_alerts
        extra = {"ai": alert_card.ai(p), "stake": value_alerts.pstake(p)}
    except Exception as e:
        print(f"::notice::live prices: no AI calls kept for the card ({type(e).__name__} {e})")
    items = load()
    rid = f"{p['key']}|{p['start']}"
    ids = [[m["channel_id"], m["id"]] for m in msgs if isinstance(m, dict) and m.get("id")]
    old = next((x for x in items if x["id"] == rid), None)
    if old:   # re-alert (better price): track the new messages too, start from the new price
        old["msgs"] += [i for i in ids if i not in old["msgs"]]
        if not p.get("da"):   # a re-post without its own AI review keeps the first one
            extra.pop("ai", None)
        old.update(price=p["price"], book=p["book"], repriced=datetime.now(timezone.utc).isoformat(), **extra)
    else:
        items.append({"id": rid, "msgs": ids, "sel": p.get("sel", ""), "ev": lg["ev"], "mk": lg["mk"],
                      "desc": lg.get("desc") or "", "side": lg["side"], "point": lg.get("point"),
                      "fair": lg.get("fair"), "price": p["price"], "book": p["book"], "start": p["start"],
                      "at": datetime.now(timezone.utc).isoformat(), "seen": {}, "h": None, **extra})
    save(items)


def prices(ev, it):
    """{bookie short name: (price, last_update)} for this exact selection, main or alt line."""
    import picks
    mk, out = it["mk"].replace("_alternate", ""), {}
    for bk in ev.get("bookmakers") or []:
        if bk.get("key") == "betfair_ex_au":
            continue   # exchange back price isn't a bookie price (commission, liquidity)
        for m in bk.get("markets") or []:
            if m.get("key") not in (mk, mk + "_alternate"):
                continue
            for o in m.get("outcomes") or []:
                if (o.get("description") or "") == it["desc"] and o.get("name") == it["side"] and o.get("point") == it["point"]:
                    name = picks.SHORT.get(bk["key"], bk.get("title") or bk["key"])
                    if o["price"] > out.get(name, (0,))[0]:
                        out[name] = (o["price"], m.get("last_update") or bk.get("last_update"))
    return out


def moved(ev, it):
    """The line's moved off our number at every bookie: (new main point, {bookie: price on our side there}, fair price
    at OUR line read off the new one (bet_log._shifted) or None), else None. Dec 2026: the Morant Under 28.5 panel
    just said "No prices right now" while the market had gone to 30.5, which is the most useful thing to tell members."""
    import picks
    if not it.get("desc") or it.get("point") is None:
        return None
    mk, pts = it["mk"].replace("_alternate", ""), {}
    for bk in ev.get("bookmakers") or []:
        if bk.get("key") == "betfair_ex_au":
            continue
        for m in bk.get("markets") or []:
            if m.get("key") != mk:   # main market only: that's where the line sits now
                continue
            for o in m.get("outcomes") or []:
                if (o.get("description") or "") == it["desc"] and o.get("name") == it["side"] and o.get("point") is not None:
                    pts.setdefault(float(o["point"]), {})[picks.SHORT.get(bk["key"], bk.get("title") or bk["key"])] = o["price"]
    if not pts:
        return None
    p2 = max(pts, key=lambda p: len(pts[p]))   # the line most bookies are on
    if abs(p2 - float(it["point"])) < 1e-9:
        return None
    fair = None
    try:
        import bet_log
        sk = it.get("sk") or ("americanfootball_nfl" if any(x in it["mk"] for x in ("_yds", "receptions", "pass_", "rush_"))
                              else "basketball" if any(x in it["mk"] for x in ("points", "rebounds", "assists", "threes", "blocks", "steals")) else "")
        prob, _ = bet_log._shifted(ev, {"mk": mk, "desc": it["desc"], "side": it["side"], "point": it["point"], "sport_key": sk})
        fair = round(1 / prob, 2) if prob else None
    except Exception:
        pass
    return p2, pts[p2], fair


def embed(it, now_px, now, final=False, mv=None):
    alerted, fair = float(it["price"]), it.get("fair")
    rows = sorted(now_px.items(), key=lambda x: -x[1][0])
    best = rows[0][1][0] if rows else None
    lines = []
    for i, (bk, (px, _)) in enumerate(rows[:MAX_BOOKS]):
        was = it["seen"].get(bk)
        move = "" if was is None or abs(px - was) < 0.005 else (" ⬆️" if px > was else " ⬇️")
        star = "**" if i == 0 else ""
        mark = " 💰" if fair and px > float(fair) else ""
        lines.append(f"{star}{bk} ${px:.2f}{star}{move}{mark}")
    gone = [bk for bk in it["seen"] if bk not in now_px]
    if gone and not (mv and not rows):   # a moved line isn't a pulled market
        lines.append(f"-# Pulled / suspended: {', '.join(gone[:6])}")
    if not rows and mv:
        p2, bks, mfair = mv
        pt = float(it["point"])
        worse = (p2 > pt) if it["side"] == "Under" else (p2 < pt)   # Under: line going up = market expects more
        for bk, px in sorted(bks.items(), key=lambda x: -x[1])[:MAX_BOOKS]:
            lines.append(f"{bk} {it['side']} {p2:g} ${px:.2f}")
        if mfair:
            lines.append(f"Fair price on our {it['side']} {pt:g} now about ${mfair:.2f} (read off the new line)")
    elif not rows:
        lines.append("Market's off at every bookie right now (suspended or pulled).")
    if best is None and mv:
        p2, _, mfair = mv
        if worse:
            head, colour = f"📉 Line moved against us · now {it['side']} {p2:g} (we're on {float(it['point']):g}) · don't bet the new line off this alert", RED
        else:
            head, colour = f"📈 Line moved our way · now {it['side']} {p2:g} (we're on {float(it['point']):g})", GREEN
    elif best is None:
        head, colour = "⚠️ Market's off at every bookie · don't bet until it reopens and reprices", GREY
    elif fair and best > float(fair):
        head, colour = f"✅ Still value · best ${best:.2f} vs fair ${float(fair):.2f}", GREEN
    elif fair:
        head, colour = f"❌ No longer value · best ${best:.2f}, fair is ${float(fair):.2f}", RED
    else:
        head, colour = f"Best ${best:.2f}", GREEN if best >= alerted else RED
    diff = "" if best is None else f" · now {'+' if best >= alerted else ''}{best - alerted:.2f}"
    when = now.astimezone(MEL).strftime("%-I:%M%p").lower()
    foot = (f"Closed at the start · {when}" if final else f"Updated {when} · refreshes every 5 min (props every 30)") \
        + f" · alerted ${alerted:.2f} {it['book']}{diff}"
    title = ("🔒 Prices at the start" if final else "📊 Live prices") + " · 💰 = above fair"
    return {"title": title, "description": head + "\n\n" + "\n".join(lines), "color": colour, "footer": {"text": foot[:2000]}}


def edit(it, embs):
    ok = False
    for cid, mid in list(it["msgs"]):
        try:
            try:
                discord_post._call("PATCH", f"/channels/{cid}/messages/{mid}", {"embeds": embs})
            except Exception as e:
                if len(embs) < 2 or "400" not in str(e):
                    raise
                print(f"::warning::live prices: Discord turned down the numbers card on {mid}, sending prices only")
                discord_post._call("PATCH", f"/channels/{cid}/messages/{mid}", {"embeds": embs[:1]})
            ok = True
        except Exception as e:
            if "404" in str(e):   # message deleted: stop tracking it
                it["msgs"].remove([cid, mid])
            print(f"::notice::live prices: couldn't edit {mid}: {type(e).__name__} {e}")
    return ok


def main():
    if not (KEY and discord_post.enabled()):
        print("live prices: ODDS_ALERTS_KEY / Discord secrets not set, skipping")
        return
    items = load()
    if not items:
        print("live prices: nothing to track")
        return
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import bet_log
    data = bet_log.load_data()
    evs = {}
    for sec in ("odds", "props"):
        for e in ((data.get(sec) or {}).get("events") or []):
            evs[e["id"]] = e
    if not evs:
        print("live prices: no odds data this run")
        return
    lineups = {}
    try:   # NBA lineups + injury report (nba_alerts.py), for the numbers card
        with open(os.environ.get("LINEUPS", "lineups-data/lineups.json")) as f:
            lineups = json.load(f)
    except Exception as e:
        print(f"::notice::live prices: no lineups for the numbers card ({type(e).__name__})")
    record = {}
    try:   # settled bets, for the AI record on the image card
        with open(os.path.join(OUT, "record.json")) as f:
            record = json.load(f)
    except Exception as e:
        print(f"::notice::live prices: no record for the card ({type(e).__name__})")
    now, keep, edited = datetime.now(timezone.utc), [], 0
    for it in items:
        start = _parse(it["start"])
        if now - start > timedelta(hours=2) or not it["msgs"]:
            continue   # done (locked at the start last run, or every message gone)
        final = now >= start
        if final and it.get("locked"):
            continue
        ev = evs.get(it["ev"])
        if not ev and not final:
            keep.append(it)   # this run didn't pull that sport: try next run
            continue
        px = prices(ev, it) if ev else {}
        if final and not px:
            px = {k: (v, None) for k, v in it["seen"].items()}   # lock on the last prices we saw
        mv = None
        if ev and not px:
            try:
                mv = moved(ev, it)
            except Exception as e:
                print(f"::notice::live prices: line-move check failed for {it.get('sel')}: {e}")
        if final and not px and not mv and it.get("mv"):
            mv = tuple(it["mv"])   # lock on the last moved line we saw
        if mv:
            it["mv"] = list(mv)
            against = (mv[0] > float(it["point"])) if it["side"] == "Under" else (mv[0] < float(it["point"]))
            if against and not final and not it.get("mv_warned"):   # one heads-up to Jayden's phone per bet
                try:
                    import value_alerts as va
                    if va.TOPIC and va._push(va.TOPIC, f"📉 Line moved against · {it.get('sel', '')}",
                                             [f"Market's now {it['side']} {mv[0]:g}, we tipped {float(it['point']):g} @ ${float(it['price']):.2f}."]
                                             + ([f"Fair on our line ~${mv[2]:.2f} now."] if mv[2] else [])
                                             + ["Don't chase it at the old number."], priority=3):
                        it["mv_warned"] = True
                except Exception as e:
                    print(f"::notice::live prices: line-move push failed: {e}")
        emb = embed(it, px, now, final, mv)
        if not final:   # the numbers behind it (detail.py); at the start it stays as it was
            try:
                import detail
                it["card"] = detail.card(data, it, lineups) or it.get("card")
            except Exception as e:
                print(f"::warning::numbers card failed for {it.get('sel')}: {type(e).__name__} {e}")
        embs = [emb] + ([it["card"]] if it.get("card") else [])   # an edit replaces every embed, so always send both
        h = hashlib.sha1(json.dumps([[e["description"], e["title"]] for e in embs], sort_keys=True).encode()).hexdigest()[:10]
        stale = now - _parse(it.get("t") or it["at"]) >= timedelta(minutes=15)   # keep "Updated" fresh even when nothing moved
        if h != it.get("h") or final or stale:
            if edit(it, embs):
                edited += 1
            it["h"], it["t"] = h, now.isoformat()
        if not final:   # the image card, once per message (off unless ALERT_CARDS=1)
            try:
                import alert_card
                alert_card.attach(it, data, lineups, record)
            except Exception as e:
                print(f"::warning::alert card: {type(e).__name__} {e}")
        if px:
            it["seen"] = {k: v[0] for k, v in px.items()}
        if final:
            it["locked"] = True
        keep.append(it)
    save(keep)
    print(f"live prices: {edited} alerts edited, {len(keep)} tracked")


if __name__ == "__main__":
    main()
