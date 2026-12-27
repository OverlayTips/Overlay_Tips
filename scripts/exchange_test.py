"""Background test: would Novig + ProphetX (US betting exchanges) make a good second check on Pinnacle?

The idea being tested: a Pinnacle-priced prop only posts if at least one of them also makes it value. No line at
either = Pinnacle decides, as now. This never alerts or blocks anything: the only push is one summary to Jayden at
the end. fetch_odds.py stores their prices under "xsharp", which nothing else reads.

  log      - every NBA/NFL prop alert that was posted off Pinnacle's line, in the run it's first logged:
             "agree" (one or both make it value), "against" (they have the line, neither does) or "none" (no usable line).
  usable   - both sides priced at our exact line, and the two chances add to MIN_TOTAL-MAX_TOTAL. Outside that the
             market's too thin or stale to mean anything.
  coverage - share of Pinnacle's two-sided props that they price too, read once per game inside 3h of the start.
  results  - copied from the bet log: closing line value (CLV, against Pinnacle's close, not theirs) and win/loss.
  verdict  - after TEST_DAYS and MIN_CHECKED settled bets they had a line on (or GIVE_UP_DAYS).

State: odds-data/exchange_log.json (encrypted with ODDS_ALERTS_KEY). Actions logs are public: totals only, never a pick.
Env: ODDS_ALERTS_KEY, ODDS_PAGE_PASSWORD, NTFY_TOPIC (the one summary)
"""
import json, os, re, sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bet_log, picks

PATH = os.path.join(bet_log.OUT, "exchange_log.json")
NAMES = {"novig": "Novig", "prophetx": "ProphetX"}
SPORTS = ("basketball_nba", "americanfootball_nfl")
MIN_TOTAL, MAX_TOTAL = 0.97, 1.10
FRESH = timedelta(minutes=10)      # only bets logged this run: later prices aren't what the check would have seen
COVER_WINDOW = timedelta(hours=3)
TEST_DAYS, GIVE_UP_DAYS, MIN_CHECKED = 14, 42, 50
MIN_SIDE = 12                      # both groups need this many to compare them


def fair(bk, mk, desc, side, point):
    """This book's no-vig chance of our side at our exact line, or None when it isn't usable."""
    mine = other = None
    for o in bet_log._outcomes(bk, mk.replace("_alternate", "")):
        if (o.get("description") or "") != desc or o.get("point") != point or (o.get("price") or 0) <= 1:
            continue
        if o["name"] == side:
            mine = max(mine or 0, o["price"])
        else:
            other = max(other or 0, o["price"])
    if not mine or not other:
        return None
    tot = 1 / mine + 1 / other
    return (1 / mine) / tot if MIN_TOTAL <= tot <= MAX_TOTAL else None


def check(ev, b):
    """{book: edge % of our price against its fair price}"""
    out = {}
    for bk in ev.get("xsharp") or []:
        q = fair(bk, b["mk"], b["desc"], b["side"], b["point"])
        if q:
            out[bk["key"]] = round((b["price"] * q - 1) * 100, 2)
    return out


def call(edges):
    return "none" if not edges else "agree" if max(edges.values()) > 0 else "against"


def coverage(ev):
    """[Pinnacle's two-sided props, then how many of those each book prices usably, then either]"""
    lines = {}
    for m in (ev.get("sharp") or {}).get("markets", []):
        for o in m.get("outcomes", []):
            if o.get("description") and o.get("point") is not None and o["name"] in ("Over", "Under"):
                lines.setdefault((m["key"].replace("_alternate", ""), o["description"], o["point"]), set()).add(o["name"])
    out = {"pin": 0, "either": 0, **{k: 0 for k in NAMES}}
    for (mk, desc, pt), sides in lines.items():
        if len(sides) < 2:
            continue
        out["pin"] += 1
        got = {bk["key"] for bk in ev.get("xsharp") or [] if fair(bk, mk, desc, "Over", pt)}
        for k in got & set(NAMES):
            out[k] += 1
        out["either"] += bool(got)
    return out


def score(rows):
    gr = [b for b in rows if b.get("result") in ("win", "loss")]
    clv = [b["clv"] for b in rows if b.get("closed") and b.get("clv") is not None]
    w = sum(b["result"] == "win" for b in gr)
    return {"n": len(rows), "graded": len(gr), "w": w, "l": len(gr) - w,
            "units": sum(b["price"] - 1 if b["result"] == "win" else -1 for b in gr),
            "clv": sum(clv) / len(clv) if clv else None}


def report(rows, cover):
    g = {c: score([b for b in rows if b["call"] == c]) for c in ("agree", "against", "none")}
    out = []
    for c, name in (("agree", "They agreed"), ("against", "They disagreed"), ("none", "No line")):
        s = g[c]
        out.append(f"{name}: {s['n']} bets, {s['w']}-{s['l']}, {s['units']:+.1f}u at 1u each"
                   + (f", CLV {s['clv']:+.1f}%" if s["clv"] is not None else ""))
    pin = sum(c["pin"] for c in cover.values())
    if pin:
        out.append("Pinnacle props they also price: " + ", ".join(
            f"{n} {100 * sum(c[k] for c in cover.values()) / pin:.0f}%" for k, n in NAMES.items()))
    a, x = g["agree"], g["against"]
    if a["graded"] + x["graded"] < MIN_CHECKED or min(a["graded"], x["graded"]) < MIN_SIDE \
            or a["clv"] is None or x["clv"] is None:
        out.append("Not enough bets to call it. Leave the check off.")
    elif a["clv"] > x["clv"] and a["units"] / a["graded"] > x["units"] / x["graded"]:
        out.append("The check helped: bets they disagreed with did worse. Still a small sample. "
                   "Tell Claude if you want it switched on.")
    else:
        out.append("The check didn't help. Leave it off.")
    return out


def main():
    key = os.environ.get("ODDS_ALERTS_KEY", "").strip()
    if not key:
        print("exchange test: ODDS_ALERTS_KEY not set, skipping")
        return
    now = datetime.now(timezone.utc)
    log = {"began": now.isoformat(), "bets": [], "cover": {}, "done": False}
    if os.path.exists(PATH):   # unreadable = stop here (an error), never start again over the top of it
        with open(PATH) as f:
            log = picks.decrypt_with_key(json.load(f), key)
    if log.get("done"):
        print("exchange test: finished")
        return
    evs = {e["id"]: e for e in ((bet_log.load_data().get("props") or {}).get("events") or [])
           if e.get("sport_key") in SPORTS}
    logged = {b["id"]: b for b in bet_log.load_log().get("bets", [])}
    rows, age = log["bets"], now - bet_log._parse(log["began"])
    settled = sum(b["call"] != "none" and b.get("result") in ("win", "loss") for b in rows)

    if age < timedelta(days=TEST_DAYS) or settled < MIN_CHECKED:
        have = {b["id"] for b in rows}
        for i, b in logged.items():
            ev = evs.get(b.get("ev"))
            if i in have or not ev or not b.get("desc") or b.get("point") is None or b.get("tier") == "held" \
                    or b.get("side") not in ("Over", "Under") or str(b.get("src") or "").replace("hot-", "") != "pin" \
                    or now - bet_log._parse(b["t"]) > FRESH or bet_log._parse(b["start"]) <= now:
                continue
            e = check(ev, b)
            rows.append({"id": i, "sport_key": b.get("sport_key"), "side": b["side"], "price": b["price"], "t": b["t"],
                         "edge": b.get("edge"), "x": e, "call": call(e), "clv": None, "result": None})
        for i, ev in evs.items():
            left = bet_log._parse(ev["commence_time"]) - now
            if i not in log["cover"] and ev.get("sharp") and timedelta(0) < left <= COVER_WINDOW:
                log["cover"][i] = coverage(ev)
    for r in rows:   # results come from the bet log, which grades every alert anyway
        b = logged.get(r["id"])
        if b:
            r.update(clv=b.get("clv"), closed=bool(b.get("closed")), result=b.get("result"))

    settled = sum(b["call"] != "none" and b.get("result") in ("win", "loss") for b in rows)
    if age >= timedelta(days=TEST_DAYS) and (settled >= MIN_CHECKED or age >= timedelta(days=GIVE_UP_DAYS)):
        topic = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("NTFY_TOPIC", ""))
        if topic:
            import value_alerts
            log["done"] = bool(value_alerts._push(topic, "🧪 Novig + ProphetX test: result", report(rows, log["cover"]), priority=3))
    with open(PATH, "w") as f:
        json.dump(picks.encrypt_with_key(log, key), f)
    n = {c: sum(b["call"] == c for b in rows) for c in ("agree", "against", "none")}
    now_cov = [coverage(e) for e in evs.values() if e.get("sharp") and e.get("xsharp")]
    print(f"exchange test: day {age.days + 1}, {len(rows)} bets logged ({n['agree']} agree, {n['against']} against, "
          f"{n['none']} no line), {settled} settled with a line")
    print(f"exchange test coverage now: {len(now_cov)} games with exchange prices, "
          + ", ".join(f"{k} {sum(c[k] for c in now_cov)}" for k in ("pin", "novig", "prophetx", "either")))


if __name__ == "__main__":
    main()
