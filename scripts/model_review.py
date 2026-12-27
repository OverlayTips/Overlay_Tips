"""Weekly model review: Claude looks for losing pockets in the bet log, and nothing goes live without Jayden's yes.

  1. ideas    - Claude sees tables built from the OLDEST 70% of settled bets (never the rest) and suggests rules.
  2. test     - each rule is checked on the newest 30%, which Claude wasn't shown. Fails are dropped.
  3. trial    - passes run in the background for TRIAL_DAYS+ on brand new bets. Alerts don't change.
  4. ready    - still losing after the trial: Jayden is asked. Until he answers, matching bets go out at half stake.
  5. live     - only after a yes: matching bets stop alerting (value_alerts.refine) and keep being graded on CLV.
It can only ever tighten by itself (half stakes). Ideas to LOOSEN a rule go through the same steps on the skipped
bets' CLV, but a yes there still means a code change by hand.

It also checks the data feeds (stats that stopped updating, results that stopped being graded).

State: model-review/review.json (encrypted with ODDS_ALERTS_KEY, model-review branch).
Run by .github/workflows/model-review.yml: Mondays, or "Run workflow" with approve / reject / lift = a rule id (R3).
Logs are public: only totals are printed, never a pick. Env: ODDS_ALERTS_KEY, ODDS_PAGE_PASSWORD, ANTHROPIC_API_KEY,
NTFY_TOPIC, APPROVE, REJECT, LIFT, FORCE=1 (run again in the same week).
"""
import json, os, re, sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

MEL = ZoneInfo("Australia/Melbourne")
PATH = os.environ.get("MODEL_REVIEW", "model-review/review.json")
TRAIN = 0.7
MIN_TRAIN, MIN_TEST, MIN_TRIAL = 25, 12, 12
MIN_SKIP_TEST, MIN_SKIP_TRIAL = 20, 15
TRIAL_DAYS, TRIAL_GIVE_UP = 14, 42
MAX_TRIALS = 5        # more at once and one passes by luck
MAX_SHARE = 0.35      # a rule covering more of the alerts than this isn't a pocket, it's the whole model
BAD_CLV = 1.0         # a pocket is only "losing" if it's down units AND not clearly beating the close
GOOD_SKIP_CLV = 2.0   # skipped bets have to have beaten the close by this much for a rule to be called too tight
EXACT = ("lg", "kind", "side", "mk", "src", "ladder")
RANGE = ("edge", "price", "hrs")
ACTIVE = ("trial", "ready", "live")


# ---------------- rules (also used by value_alerts.py) ----------------
def _dt(iso):
    return datetime.fromisoformat(str(iso).replace("Z", "+00:00"))


def feats(b):
    """What a rule can look at, from a bet log row (or the same fields at alert time)."""
    mk = str(b.get("mk") or "")
    try:
        hrs = (_dt(b["start"]) - _dt(b["t"])).total_seconds() / 3600
    except Exception:
        hrs = None
    return {"lg": b.get("lg") or b.get("sport_key"), "kind": "prop" if b.get("desc") else "game",
            "side": b.get("side") if b.get("side") in ("Over", "Under") else "Team",
            "mk": mk.replace("_alternate", ""), "ladder": mk.endswith("_alternate"),
            "src": str(b.get("src") or "").replace("hot-", "") or "mkt",
            "edge": b.get("edge"), "price": b.get("price"), "hrs": hrs}


def clean_rule(r):
    """A rule with only known fields and sane types, or None. Ranges are [low, high): low <= x < high."""
    if not isinstance(r, dict):
        return None
    out = {}
    for k in EXACT:
        v = r.get(k)
        if v is None or v == "":
            continue
        if k == "ladder":
            if not isinstance(v, bool):
                return None
        elif not isinstance(v, str):
            return None
        out[k] = v
    for k in RANGE:
        for end in ("_min", "_max"):
            v = r.get(k + end)
            if v is None:
                continue
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                return None
            out[k + end] = float(v)
    return out if out else None


def match(rule, b):
    if not rule:
        return False
    f = feats(b)
    for k, v in rule.items():
        if k in EXACT:
            if f[k] != v:
                return False
        else:
            x = f[k[:-4]]
            if x is None or (k.endswith("_min") and x < v) or (k.endswith("_max") and x >= v):
                return False
    return True


def load_state():
    key = os.environ.get("ODDS_ALERTS_KEY", "").strip()
    try:
        import picks
        with open(PATH) as f:
            return picks.decrypt_with_key(json.load(f), key)
    except FileNotFoundError:
        return {}


_RULES = None


def active_rules():
    """[(id, status, rule)] that touch alerts: ready = half stake, live = blocked. Any problem = no rules."""
    global _RULES
    if _RULES is None:
        try:
            _RULES = [(r["id"], r["status"], r["rule"]) for r in load_state().get("rules") or []
                      if r["status"] in ("ready", "live") and r["type"] == "block" and clean_rule(r["rule"])]
        except Exception as e:
            print(f"::warning::model review rules not read: {type(e).__name__}")
            _RULES = []
    return _RULES


def verdict(p):
    """(status, id) of the strictest rule on this pick at alert time, or (None, None)."""
    lg = p.get("log") or {}
    if not lg or lg.get("src") == "news" or not active_rules():
        return None, None
    b = {**lg, "lg": p.get("lg"), "price": p.get("price"), "edge": p.get("edge"), "start": p.get("start"),
         "t": datetime.now(timezone.utc).isoformat()}
    hits = {st: i for i, st, r in active_rules() if match(r, b)}
    return next(((s, hits[s]) for s in ("live", "ready") if s in hits), (None, None))


# ---------------- numbers ----------------
def score(bets):
    gr = [b for b in bets if b.get("result") in ("win", "loss")]
    clv = [b["clv"] for b in bets if b.get("clv") is not None]
    st = sum(b.get("stake") or 1 for b in gr)
    u = sum(((b["price"] - 1) if b["result"] == "win" else -1) * (b.get("stake") or 1) for b in gr)
    return {"n": len(gr), "w": sum(b["result"] == "win" for b in gr), "u": round(u, 1),
            "roi": round(100 * u / st, 1) if st else None, "clv_n": len(clv),
            "clv": round(sum(clv) / len(clv), 2) if clv else None}


def losing(s, need):
    return s["n"] >= need and s["u"] < 0 and (s["clv_n"] < need / 2 or s["clv"] < BAD_CLV)


def too_tight(s, need):
    return s["clv_n"] >= need and s["clv"] >= GOOD_SKIP_CLV


def txt(s, skips=False):
    if skips:
        return f"{s['clv_n']} skipped bets, CLV {s['clv']:+.1f}%" if s["clv_n"] else "no skipped bets yet"
    return f"{s['w']}-{s['n'] - s['w']}, {s['u']:+.1f}u" + (f", CLV {s['clv']:+.1f}%" if s["clv"] is not None else "")


def split(bets):
    bets = sorted(bets, key=lambda b: b["start"])
    i = int(len(bets) * TRAIN)
    return bets[:i], bets[i:]


def reason(why):
    """'NFL prop under 5% edge' and 'only +3.1% ...' -> one name per rule, whatever the numbers were."""
    w = re.sub(r"\(.*?\)", "", str(why or ""))
    w = re.sub(r"[+-]?\d+(\.\d+)?%?", "#", w)
    return re.sub(r"\s+", " ", w).strip(" :,")[:70]


def usable_skip(b):   # these come back and alert later, or can't be judged on price
    w = str(b.get("why") or "")
    return not w.startswith(("held till", "waiting for", "player stats out of date", "injury feed", "waiting on", "model review"))


BANDS = {"edge": (0, 3, 4, 5, 6, 8, 10, 15, 99), "price": (1, 1.5, 1.7, 1.9, 2.1, 2.5, 3.6), "hrs": (0, 1, 3, 6, 12, 200)}


def tables(train):
    f = [(feats(b), b) for b in train]

    def band(k, x):
        for lo, hi in zip(BANDS[k], BANDS[k][1:]):
            if x is not None and lo <= x < hi:
                return f"{k} {lo}-{hi}"
        return f"{k} ?"
    cuts = {"league + kind": lambda x: (x["lg"], x["kind"]), "league + kind + side": lambda x: (x["lg"], x["kind"], x["side"]),
            "league + market + side": lambda x: (x["lg"], x["mk"], x["side"], "ladder" if x["ladder"] else "main"),
            "league + price source + side": lambda x: (x["lg"], x["src"], x["side"]),
            "kind + side + edge": lambda x: (x["kind"], x["side"], band("edge", x["edge"])),
            "kind + side + price": lambda x: (x["kind"], x["side"], band("price", x["price"])),
            "league + side + hours out": lambda x: (x["lg"], x["side"], band("hrs", x["hrs"]))}
    out = []
    for name, fn in cuts.items():
        g = {}
        for x, b in f:
            g.setdefault(fn(x), []).append(b)
        out.append(f"## {name}")
        for k, v in sorted(g.items(), key=lambda kv: str(kv[0])):
            s = score(v)
            if s["n"] >= 15:
                out.append(f"{' | '.join(map(str, k))}: {txt(s)}")
    return "\n".join(out)


def ideas(train, skips, tried):
    import claude_ai
    sk = {}
    for b in skips:
        sk.setdefault(reason(b.get("why")), []).append(b)
    skt = "\n".join(f"{k}: {txt(score(v), True)}" for k, v in sorted(sk.items()) if score(v)["clv_n"] >= 15)
    prompt = (
        "You review the betting log of a sports value-bet model. Find pockets of bets it should stop alerting, and rules "
        "that look too tight. CLV = how far the price taken beat the closing price; it's a steadier signal than units.\n\n"
        f"Settled bets (win-loss, units, average CLV), only groups of 15+:\n{tables(train)}\n\n"
        f"Bets the model's own rules skipped, by reason (CLV only):\n{skt or 'none'}\n\n"
        f"Already tried, don't suggest again: {json.dumps(tried)}\n\n"
        "Your ideas will be tested on newer bets you haven't been shown, so avoid overfitting: prefer simple rules (1-3 "
        "conditions) with a believable betting reason, a big sample, and BOTH losing units and CLV under 1%. Few or no "
        "ideas is a fine answer. Never suggest a pocket just because of a bad win-loss run when its CLV is strong.\n"
        'Reply as JSON: {"block": [{"rule": {...}, "name": "max 8 plain words", "why": "one short plain sentence"}], '
        '"loosen": [{"reason": "exact skip reason from the list", "why": "one short plain sentence"}]}. '
        "At most 5 block and 2 loosen. Rule fields, all optional: lg, kind (prop/game), side (Over/Under/Team), mk, "
        "src (pin/fd/mkt), ladder (true/false), edge_min, edge_max, price_min, price_max, hrs_min, hrs_max "
        "(min is inclusive, max is exclusive). Use values exactly as they appear above.")
    r = claude_ai.ask(prompt, json_out=True, max_tokens=4000, timeout=180, label="model review")
    return r if isinstance(r, dict) else None, claude_ai.last_error


# ---------------- feeds ----------------
def feed_problems(log, data, now, out_dir):
    probs = []
    names = {"nba": "NBA", "nbl": "NBL", "nfl": "NFL"}
    for k, st in (data.get("stats") or {}).items():
        if k in names and (st or {}).get("updated"):
            age = (now - _dt(st["updated"])).total_seconds() / 86400
            if age > 1.5:
                probs.append(f"{names[k]} player stats haven't updated for {age:.0f} days")
    try:
        age = (now - _dt(data["odds"]["updated"])).total_seconds() / 3600
        if age > 3:
            probs.append(f"the odds feed is {age:.0f} hours old")
    except Exception:
        probs.append("couldn't read the odds feed")
    g = {}
    for b in log.get("bets") or []:   # settled long enough ago that a result should be there
        if timedelta(days=1.5) < now - _dt(b["start"]) < timedelta(days=15) and str(b.get("sport_key", "")).startswith(("basketball_n", "americanfootball_nfl")) \
                and "anytime_td" not in str(b.get("mk")):
            g.setdefault(f"{b.get('lg')} {'prop' if b.get('desc') else 'game'}", []).append(b.get("result") in ("win", "loss", "void"))
    for k, v in sorted(g.items()):
        miss = v.count(False)
        if miss >= 3 and miss / len(v) > 0.3:
            probs.append(f"{miss} of {len(v)} {k} bets from the last 2 weeks have no result")
    try:
        with open(os.path.join(out_dir, "racing_log.json")) as f:
            import picks
            rl = picks.decrypt_with_key(json.load(f), os.environ["ODDS_ALERTS_KEY"].strip())
        rows = rl.get("picks") or rl.get("bets") or []
        old = [p for p in rows if now - _dt(p.get("start") or f"{p['date']}T03:00:00Z") > timedelta(days=3)]
        done = [p for p in old if p.get("result") not in (None, "", "ungraded")]
        if len(old) >= 20 and len(done) / len(old) < 0.5:
            probs.append(f"{len(old) - len(done)} of {len(old)} racing picks have no result")
    except Exception as e:
        print(f"racing check skipped: {type(e).__name__}")
    recent = [b for b in log.get("bets") or [] if now - _dt(b["t"]) < timedelta(days=7) and b.get("desc")]
    if len(recent) >= 20 and sum(bool(b.get("cv")) for b in recent) / len(recent) < 0.3:
        probs.append("Claude's side of the debate is missing on most alerts this week")
    return probs


# ---------------- the review ----------------
def settled(log):
    return [b for b in log.get("bets") or [] if b.get("tier") != "held" and b.get("src") != "news"
            and (b.get("result") in ("win", "loss") or (b.get("closed") and b.get("clv") is not None))]


def closed_skips(log):
    return [b for b in log.get("skips") or [] if b.get("closed") and b.get("clv") is not None and usable_skip(b)]


def pool_for(r, bets, skips):
    if r["type"] == "block":
        return [b for b in bets if match(r["rule"], b)]
    return [b for b in skips if reason(b.get("why")) == r["rule"]["reason"]]


def judge_trials(st, bets, skips, now):
    for r in st["rules"]:
        if r["status"] != "trial":
            continue
        new = [b for b in pool_for(r, bets, skips) if _dt(b["t"]) > _dt(r["since"])]   # only bets made after the idea
        s = r["trial"] = score(new)
        days = (now - _dt(r["since"])).days
        blk = r["type"] == "block"
        n, need = (s["n"], MIN_TRIAL) if blk else (s["clv_n"], MIN_SKIP_TRIAL)
        if days >= TRIAL_DAYS and n >= need:
            r["status"] = "ready" if (losing(s, need) if blk else too_tight(s, need)) else "failed"
        elif days >= TRIAL_GIVE_UP:
            r["status"] = "expired"
        if r["status"] != "trial":
            r["ended"] = now.isoformat()


def add_ideas(st, bets, skips, now):
    train, test = split(bets)
    strain, stest = split(skips)
    tried = [r["rule"] for r in st["rules"] if r["status"] in ACTIVE or now - _dt(r.get("ended") or r["since"]) < timedelta(days=56)]
    room = MAX_TRIALS - sum(r["status"] == "trial" for r in st["rules"])
    if room <= 0:
        return [], 0, "already testing the maximum"
    got, err = ideas(train, strain, tried)
    if got is None:
        return [], 0, err or "no reply"
    added, looked, seen = [], 0, [json.dumps(t, sort_keys=True) for t in tried]
    cand = [("block", clean_rule(x.get("rule")), x) for x in (got.get("block") or [])[:5] if isinstance(x, dict)] + \
           [("loosen", {"reason": str(x.get("reason") or "")}, x) for x in (got.get("loosen") or [])[:2] if isinstance(x, dict)]
    for typ, rule, x in cand:
        if not rule or json.dumps(rule, sort_keys=True) in seen:
            continue
        seen.append(json.dumps(rule, sort_keys=True))
        looked += 1
        r = {"type": typ, "rule": rule}
        a, b = pool_for(r, train, strain), pool_for(r, test, stest)
        sa, sb = score(a), score(b)
        if typ == "block":
            ok = losing(sa, MIN_TRAIN) and losing(sb, MIN_TEST) and len(a) + len(b) <= MAX_SHARE * len(bets)
        else:
            ok = too_tight(sa, MIN_SKIP_TEST) and too_tight(sb, MIN_SKIP_TEST)
        print(f"idea {typ} {json.dumps(rule)}: older {txt(sa, typ == 'loosen')} | newer {txt(sb, typ == 'loosen')} -> {'trial' if ok else 'dropped'}")
        if ok and len(added) < room:
            st["seq"] = st.get("seq", 0) + 1
            r.update(id=f"R{st['seq']}", status="trial", since=now.isoformat(), older=sa, newer=sb, trial=score([]),
                     name=str(x.get("name") or ("Loosen: " + rule.get("reason", "")))[:80], why=str(x.get("why") or "")[:200])
            st["rules"].append(r)
            added.append(r)
    return added, looked, None


def report(st, added, looked, err, probs, bets, skips, now):
    wk = score([b for b in bets if now - _dt(b["start"]) < timedelta(days=7)])
    for r in st["rules"]:   # the reason is stored with its numbers stripped: show a real example of it instead
        if r["type"] == "loosen":
            ex = [b["why"] for b in skips if reason(b.get("why")) == r["rule"]["reason"]]
            if ex:
                r["name"] = f'the "{ex[-1]}" skip rule'
    L = [f"Last 7 days: {txt(wk)}"]
    if probs:
        L += ["", "🔧 Broken:"] + [f"• {p}" for p in probs]
    ready = [r for r in st["rules"] if r["status"] == "ready"]
    if ready:
        L += ["", "❓ Needs your yes or no:"]
        for r in ready:
            sk = r["type"] == "loosen"
            L.append(f"• {r['id']}: {'loosen' if sk else 'stop alerting'} {r['name']}. {r['why']} Trial: {txt(r['trial'], sk)}."
                     + ("" if sk else " On half stakes till you answer."))
        L.append(f"Tell Claude \"yes {ready[0]['id']}\" or \"no {ready[0]['id']}\".")
    trial = [r for r in st["rules"] if r["status"] == "trial"]
    if trial:
        L += ["", "🧪 Testing in the background (alerts unchanged):"]
        L += [f"• {r['id']}: {'loosening ' if r['type'] == 'loosen' else ''}{r['name']} · {txt(r['trial'], r['type'] == 'loosen') if r not in added else 'new, before trial ' + txt(r['newer'], r['type'] == 'loosen')}" for r in trial]
    live = [r for r in st["rules"] if r["status"] == "live"]
    if live:
        L += ["", "✅ Live rules:"]
        for r in live:
            s = r.get("blocked") or score([])
            L.append(f"• {r['id']}: {r['name']} · {txt(s, True)}" + (f". Looks too strict now: tell Claude \"lift {r['id']}\"" if too_tight(s, 20) else ""))
    gone = [r for r in st["rules"] if r["status"] in ("failed", "expired") and r.get("ended") == now.isoformat()]
    if gone:
        L += ["", "Dropped after the trial: " + ", ".join(f"{r['id']} {r['name']}" for r in gone)]
    L.append("")
    L.append(f"No new ideas this week ({err})." if err else f"Claude had {looked} new idea{'' if looked == 1 else 's'}, {len(added)} passed the test on newer bets.")
    return L


def main():
    import bet_log, picks
    now = datetime.now(timezone.utc)
    key = os.environ.get("ODDS_ALERTS_KEY", "").strip()
    if not key:
        raise SystemExit("ODDS_ALERTS_KEY not set")
    st = load_state()   # a state file that won't decrypt stops the run, so it can't be overwritten with a blank one
    st.setdefault("rules", [])
    acts = [("live", os.environ.get("APPROVE")), ("rejected", os.environ.get("REJECT")), ("lifted", os.environ.get("LIFT"))]
    acts = [(s, i.strip().upper()) for s, i in acts if (i or "").strip()]
    if acts:
        for new, rid in acts:
            r = next((x for x in st["rules"] if x["id"] == rid), None)
            want = {"live": ("ready",), "rejected": ("trial", "ready"), "lifted": ("live",)}[new]
            if not r or r["status"] not in want:
                raise SystemExit(f"{rid} can't be set to {new} (it's {r['status'] if r else 'unknown'})")
            if new == "live" and r["type"] == "loosen":
                raise SystemExit(f"{rid} loosens a rule: change value_alerts.py by hand, then reject {rid} to close it")
            r["status"], r["ended" if new != "live" else "live_at"] = new, now.isoformat()
            print(f"{rid} is now {new}")
    else:
        week = now.astimezone(MEL).strftime("%G-W%V")
        if st.get("week") == week and os.environ.get("FORCE") != "1":
            print(f"already reviewed {week}")
            return
        log = bet_log.load_log()
        if not log.get("bets"):
            raise SystemExit("bet log empty or unreadable")
        bets, skips = settled(log), closed_skips(log)
        print(f"{len(bets)} settled bets, {len(skips)} skipped bets with a close")
        judge_trials(st, bets, skips, now)
        for r in st["rules"]:
            if r["status"] == "live":
                r["blocked"] = score([b for b in log.get("skips") or [] if b.get("closed") and str(b.get("why") or "").startswith(f"model review {r['id']} ")])
        added, looked, err = add_ideas(st, bets, skips, now)
        lines = report(st, added, looked, err, feed_problems(log, bet_log.load_data(), now, bet_log.OUT), bets, skips, now)
        print("\n".join(lines))
        topic = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("NTFY_TOPIC", ""))
        if topic:
            import value_alerts
            value_alerts._push(topic, "🧠 Weekly model review", ["\n".join(lines)[:3500]], click=value_alerts.SITE + "/record.html", priority=3)
        st["week"] = week
    st["at"] = now.isoformat()
    os.makedirs(os.path.dirname(PATH) or ".", exist_ok=True)
    with open(PATH, "w") as f:
        json.dump(picks.encrypt_with_key(st, key), f)


if __name__ == "__main__":
    main()
