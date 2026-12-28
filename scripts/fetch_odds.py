#!/usr/bin/env python3
"""Pull Aussie bookie odds (game markets + player props) from The Odds API,
keep a rolling price history, and publish it all as one password-encrypted file.

Output: OUT_DIR/data.json  ->  {"v":1,"iter":N,"salt":b64,"iv":b64,"ct":b64}
  ct = AES-256-GCM( gzip( JSON{odds, props, history} ) ), key = PBKDF2-SHA256(password, salt, N)
The odds page asks for the password and decrypts in the browser, so the public
repo only ever holds ciphertext.

Env:
  ODDS_API_KEY         required
  ODDS_PAGE_PASSWORD   required (the password for the odds page)
  SPORTS               game-market sports (default below); 'soccer_*' = every active soccer league
  MARKETS              default h2h,spreads,totals
  PROP_SPORTS          sports to pull player props for (default below)
  PROPS_EVERY_HOURS    re-pull props for a game at most this often (default 6)
  PROPS_WINDOW_HOURS   only pull props for games starting within this many hours (default 48)
  MIN_CREDITS          stop spending once remaining credits drop below this (default 50)
"""
import base64, gzip, hashlib, json, os, re, secrets, sys, urllib.request, urllib.parse, urllib.error
from datetime import datetime, timezone, timedelta

API = os.environ.get("ODDS_API_BASE", "https://api.the-odds-api.com/v4")
KEY = os.environ.get("ODDS_API_KEY", "").strip()
PASSWORD = os.environ.get("ODDS_PAGE_PASSWORD", "")
SPORTS = [s.strip() for s in os.environ.get("SPORTS",
          "basketball_nba,basketball_nbl,aussierules_afl,rugbyleague_nrl,soccer_epl,americanfootball_nfl,mma_mixed_martial_arts,"
          "tennis_*,soccer_*,rugbyleague_*,rugbyunion_*").split(",") if s.strip()]   # rugby: every active comp (World Cups etc.)
MARKETS = os.environ.get("MARKETS", "h2h,spreads,totals")
# Soccer leagues The Odds API carries player props for (others just come back empty, so they're harmless to ask for)
_SOCCER_PROP_LEAGUES = ("soccer_epl", "soccer_spain_la_liga", "soccer_italy_serie_a", "soccer_germany_bundesliga",
                        "soccer_france_ligue_one", "soccer_uefa_champs_league", "soccer_uefa_europa_league",
                        "soccer_usa_mls", "soccer_australia_aleague", "soccer_uefa_nations_league")
PROP_SPORTS = [s.strip() for s in os.environ.get("PROP_SPORTS",
               "basketball_nba,basketball_nbl,aussierules_afl,rugbyleague_nrl,americanfootball_nfl,"
               + ",".join(_SOCCER_PROP_LEAGUES)).split(",") if s.strip()]
_BBALL = ("player_points,player_rebounds,player_assists,player_threes,player_points_rebounds_assists,"
          "player_points_rebounds,player_points_assists,player_rebounds_assists,player_blocks,player_steals,"
          "player_turnovers,player_double_double,player_first_basket,"
          # ladders: every line a bookie offers (10+, 15+, 20+ points; 1+, 2+ assists ...)
          "player_points_alternate,player_rebounds_alternate,player_assists_alternate,player_threes_alternate,"
          "player_points_rebounds_assists_alternate")
# Only markets that actually come back are charged, so asking for extras costs nothing when a bookie doesn't offer them.
PROP_MARKETS = {
    "basketball_nba": _BBALL,
    "basketball_nbl": _BBALL,
    "aussierules_afl": ("player_disposals,player_goal_scorer_anytime,player_goal_scorer_first,player_goals_scored_over,"
                        "player_marks_over,player_tackles_over,player_afl_fantasy_points"),
    "rugbyleague_nrl": "player_try_scorer_anytime,player_try_scorer_first,player_try_scorer_over",
    "americanfootball_nfl": ("player_pass_yds,player_pass_tds,player_pass_completions,player_pass_attempts,"
                             "player_pass_interceptions,player_rush_yds,player_rush_attempts,player_receptions,"
                             "player_reception_yds,player_anytime_td,player_1st_td"),
}
_SOCCER = ("player_goal_scorer_anytime,player_first_goal_scorer,player_shots_on_target,player_shots,"
           "player_assists,player_to_receive_card")
PROP_MARKETS.update({lg: _SOCCER for lg in _SOCCER_PROP_LEAGUES})
PROPS_EVERY = timedelta(hours=float(os.environ.get("PROPS_EVERY_HOURS", "6")))
PROPS_WINDOW = timedelta(hours=float(os.environ.get("PROPS_WINDOW_HOURS", "48")))
# CLV: stale Aussie prop prices get fixed within 10-20 min of a sharp move, so a flat 30-min re-pull misses most of
# them. Re-pull more often the closer the game is (that's when news lands and lines move), less often far out.
PROPS_NEAR = [(timedelta(hours=3), timedelta(minutes=float(os.environ.get("PROPS_NEAR_MIN", "10")))),
              (timedelta(hours=8), timedelta(minutes=float(os.environ.get("PROPS_MID_MIN", "20"))))]
PROPS_FAR, PROPS_FAR_EVERY = timedelta(hours=24), timedelta(minutes=float(os.environ.get("PROPS_FAR_MIN", "60")))
INJ_REFRESH = timedelta(hours=12)   # NBA injury report / lineups changed: re-pull NBA games starting within this


def props_every(start):
    """How stale a game's props can get before the next re-pull. PROPS_EVERY (the workflow's setting) is the
    normal gap; near tip it tightens, more than a day out it loosens. PROPS_EVERY 0 (fresh_props) always wins."""
    if PROPS_EVERY <= timedelta(0):
        return PROPS_EVERY
    left = start - NOW
    for within, every in PROPS_NEAR:
        if left <= within:
            return min(PROPS_EVERY, every)
    return max(PROPS_EVERY, PROPS_FAR_EVERY) if left > PROPS_FAR else PROPS_EVERY


NFL_INJ_REFRESH = timedelta(hours=36)   # NFL designations land ~2 days out, inactives ~90 min before kick-off
NFL_STATE = os.environ.get("NFL_STATE", "alerts-state/nfl_state.json")   # nfl_alerts.py's state (nfl-alerts-state branch)


def nfl_injury_sig():
    """Fingerprint of the NFL injury designations + game-day actives/inactives (nfl_alerts.py keeps them as
    {designation id: [game status, active]}), so a change re-pulls the NFL props straight away."""
    try:
        with open(NFL_STATE) as f:
            d = (json.load(f) or {}).get("d") or {}
        return hashlib.sha1(json.dumps(sorted(d.items())).encode()).hexdigest()[:12] if d else None
    except FileNotFoundError:
        return None
    except Exception as e:
        print("NFL injury fingerprint failed:", type(e).__name__, e)
        return None


def nfl_outs():
    """{name: {t, pos, since}} of NFL players out / doubtful / inactive this week (nfl_alerts.py)."""
    try:
        with open(NFL_STATE) as f:
            return (json.load(f) or {}).get("outs") or {}
    except Exception:
        return {}


def nfl_questionable():
    """Names of NFL players listed questionable and not yet confirmed active (nfl_alerts.py)."""
    try:
        with open(NFL_STATE) as f:
            return (json.load(f) or {}).get("q") or []
    except Exception:
        return []


def nfl_availability(overlays, outs, ques):
    """NFL player props: drop out / doubtful / inactive players, flag questionable ones "Q" (half stake)."""
    from player_stats import norm
    gone, q = {norm(n) for n in outs or ()}, {norm(n) for n in ques or ()}
    keep = []
    for o in overlays:
        if o.get("sport_key") == "americanfootball_nfl" and o.get("desc"):
            k = norm(o["desc"])
            if k in gone:
                print(f"dropped (out / doubtful / inactive): {o['pick']}")
                continue
            if k in q:
                o["inj"] = "Q"
        keep.append(o)
    return keep


def injury_sig():
    """Fingerprint of the NBA injury report + confirmed lineups, so a change re-pulls tonight's NBA props
    straight away (that's exactly when the bookies' prices go stale)."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import injuries
        a = injuries.Availability()
        if not a.ok:
            return None
        return hashlib.sha1(json.dumps([sorted(a.inj.items()), sorted(a.confirmed)]).encode()).hexdigest()[:12]
    except Exception as e:
        print("injury fingerprint failed:", type(e).__name__, e)
        return None
SHARP_BOOK = os.environ.get("SHARP_BOOK", "pinnacle")
# Pinnacle = the benchmark "true" price. Game markets: every sport ("*"). Props: where Pinnacle actually posts them
# (only markets that come back are charged, so asking where it has none is free).
SHARP_SPORTS = [x.strip() for x in os.environ.get("SHARP_SPORTS", "*").split(",") if x.strip()]
SHARP_PROP_SPORTS = [x.strip() for x in os.environ.get(
    "SHARP_PROP_SPORTS", "basketball_nba,basketball_nbl,americanfootball_nfl,soccer_epl").split(",") if x.strip()]


# Backup sharp book for props: FanDuel (sharp on US props) fills the fair price where Pinnacle has no line.
# Asked for in the same call as Pinnacle (up to 10 bookies = 1 region of credits). Set PROP_BACKUP_BOOK="" to turn off.
PROP_BACKUP_BOOK = os.environ.get("PROP_BACKUP_BOOK", "fanduel").strip()
# Background test (scripts/exchange_test.py, Dec 2026): US exchange prices, asked for in the same call. Stored under
# "xsharp", which only that test reads: they never set a fair price, an alert or a page. XSHARP_BOOKS="" turns it off.
XSHARP_BOOKS = [x.strip() for x in os.environ.get("XSHARP_BOOKS", "novig,prophetx").split(",") if x.strip()]
XSHARP_SPORTS = ("basketball_nba", "americanfootball_nfl")


def sharp_for(sk, lst):
    return any(sk == x or (x.endswith("*") and sk.startswith(x[:-1])) for x in lst)
MIN_CREDITS = int(os.environ.get("MIN_CREDITS", "50"))
OUT = os.environ.get("OUT_DIR", "odds-data")
ITER = 250_000
KEEP_AFTER_START = timedelta(hours=6)   # drop games this long after tip-off

NOW = datetime.now(timezone.utc)
TS = NOW.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


# ---------------- crypto ----------------
def _key(salt):
    return hashlib.pbkdf2_hmac("sha256", PASSWORD.encode(), salt, ITER, 32)


def encrypt(obj):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    salt, iv = secrets.token_bytes(16), secrets.token_bytes(12)
    pt = gzip.compress(json.dumps(obj, separators=(",", ":")).encode())
    ct = AESGCM(_key(salt)).encrypt(iv, pt, None)
    b = lambda x: base64.b64encode(x).decode()
    return {"v": 1, "iter": ITER, "salt": b(salt), "iv": b(iv), "ct": b(ct)}


def decrypt(bundle):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    d = lambda k: base64.b64decode(bundle[k])
    salt = d("salt")
    key = hashlib.pbkdf2_hmac("sha256", PASSWORD.encode(), salt, bundle.get("iter", ITER), 32)
    return json.loads(gzip.decompress(AESGCM(key).decrypt(d("iv"), d("ct"), None)))


def load_previous():
    try:
        with open(os.path.join(OUT, "data.json")) as f:
            return decrypt(json.load(f))
    except Exception as e:  # first run, or password changed
        print("No previous data loaded:", type(e).__name__)
        return {}


# ---------------- API ----------------
class Api:
    def __init__(self):
        self.remaining = None
        self.used = None
        self.errors = []

    def get(self, path, **params):
        params["apiKey"] = KEY
        url = f"{API}{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"User-Agent": "overlay-tips-odds/1.1"})
        with urllib.request.urlopen(req, timeout=30) as r:
            if r.headers.get("x-requests-remaining") is not None:
                self.remaining = int(float(r.headers["x-requests-remaining"]))
                self.used = int(float(r.headers.get("x-requests-used", 0)))
            return json.load(r)

    def low(self):
        return self.remaining is not None and self.remaining < MIN_CREDITS

    def try_get(self, label, path, **params):
        if self.low():
            self.errors.append(f"skipped {label}: only {self.remaining} credits left")
            return None
        try:
            return self.get(path, **params)
        except urllib.error.HTTPError as e:
            self.errors.append(f"{label}: HTTP {e.code} {e.read()[:200].decode(errors='ignore')}")
        except Exception as e:
            self.errors.append(f"{label}: {type(e).__name__} {e}")
        return None


# ---------------- history ----------------
def okey(market, o):
    # one series per side; game lines keep one series through line moves (-4.5 -> -6.5 is a move),
    # player props get one series per line so prices are only ever compared at the same line
    who = o.get("description")
    if who:
        return f"{market}|{who}|{o['name']}|{o.get('point')}"
    return f"{market}|{o['name']}"


def record(hist, ev):
    import picks
    main = picks.main_points(ev)
    best = {}
    for bk in ev.get("bookmakers", []):
        for m in bk.get("markets", []):
            if m["key"].endswith("_lay") or m["key"].endswith("_alternate"):
                continue   # ladders (10+, 15+ ...) aren't tracked over time
            for o in m.get("outcomes", []):
                mp = main.get((m["key"], o.get("description") or "", o["name"]))
                if mp is not None and o.get("point") != mp:
                    continue
                k = okey(m["key"], o)
                if k not in best or o["price"] > best[k][0]:
                    best[k] = (o["price"], bk["key"], o.get("point"))
    he = hist.setdefault(ev["id"], {"commence_time": ev["commence_time"], "series": {}})
    he["commence_time"] = ev["commence_time"]
    items = list(best.items())
    # props: also keep one series per player+side that follows the main line, so line moves show up
    items += [(k.rsplit("|", 1)[0] + "|main", v) for k, v in best.items() if k.count("|") == 3]
    for k, (price, book, point) in items:
        ser = he["series"].setdefault(k, [])
        if not ser or ser[-1][1] != price or ser[-1][3] != point:
            ser.append([TS, price, book, point])
        ser[:] = ser[:1] + ser[1:][-47:]   # opener + last 47 changes


def record_bookies(hist, ev):
    """Player props: every bookie's price at the main line plus the fair price, one snapshot per change.
    hist[id]["px"]["market|player"] = [[TS, {side: [point, fair_price, {book: price}]}], ...]"""
    import picks
    he = hist.setdefault(ev["id"], {"commence_time": ev["commence_time"], "series": {}})
    px = he.setdefault("px", {})
    for mk, desc, sides, main in picks._groups(ev):
        if len(sides) < 2 or (not desc and not ev.get("sharp")):
            continue   # game markets only with a Pinnacle price (sharp-move alerts read this history)
        books = set.intersection(*(set(b) for b in sides.values()))
        fair, src = picks.sharp_fair(ev, mk, desc, sides, main), "pin"
        if not fair and desc:
            fair, src = picks.sharp_fair(ev, mk, desc, sides, main, key="sharp2"), "fd"
        if not fair:
            src = "mkt"
        if not fair and not desc:
            continue
        if not fair and len(books) >= picks.MIN_BOOKS:
            per = {s: [] for s in sides}
            for b in books:
                inv = {s: 1 / sides[s][b][0] for s in sides}
                tot = sum(inv.values())
                for s in sides:
                    per[s].append(inv[s] / tot)
            fair = {s: picks.median(v) for s, v in per.items()}
        snap = {s: [main.get(s), round(1 / fair[s], 3) if (fair or {}).get(s) else None,
                    {b: p for b, (p, _) in bk.items()}, src] for s, bk in sides.items()}
        ser = px.setdefault(f"{mk}|{desc}", [])
        if ser and ser[-1][1] == snap:
            continue
        ser.append([TS, snap])
        ser[:] = ser[:1] + ser[1:][-23:]   # opener + last 23 changes


def fetch_props(api, sk, ev):
    """One call for all prop markets; if the API rejects the list (e.g. a market not offered
    for that sport), fall back to one market per call and merge. Returns (data, calls)."""
    path = f"/sports/{sk}/events/{ev['id']}/odds"
    label = f"props {ev['home_team']} v {ev['away_team']}"
    kw = dict(regions="au", oddsFormat="decimal", dateFormat="iso")
    if api.low():
        api.errors.append(f"skipped {label}: only {api.remaining} credits left")
        return None, 0
    try:
        return api.get(path, markets=PROP_MARKETS[sk], **kw), 1
    except urllib.error.HTTPError as e:
        if e.code != 422:
            api.errors.append(f"{label}: HTTP {e.code} {e.read()[:200].decode(errors='ignore')}")
            return None, 1
    merged, calls = None, 1
    books = {}
    for m in PROP_MARKETS[sk].split(","):
        if api.low():
            break
        calls += 1
        try:
            d = api.get(path, markets=m, **kw)
        except urllib.error.HTTPError:
            continue
        merged = merged or {k: v for k, v in d.items() if k != "bookmakers"}
        for bk in d.get("bookmakers", []):
            books.setdefault(bk["key"], {**bk, "markets": []})["markets"].extend(bk.get("markets", []))
    if merged is None:
        api.errors.append(f"{label}: no prop markets accepted")
        return None, calls
    merged["bookmakers"] = list(books.values())
    return merged, calls


def main():
    if not KEY:
        sys.exit("ODDS_API_KEY not set")
    if not PASSWORD:
        sys.exit("ODDS_PAGE_PASSWORD not set: refusing to publish unprotected odds")
    os.makedirs(OUT, exist_ok=True)
    prev = load_previous()
    api = Api()

    sports = api.get("/sports")          # free
    active = {s["key"]: s["title"] for s in sports if s.get("active")}
    games = [s["key"] for s in sports if s.get("active") and not s.get("has_outrights")]
    only = [x.strip() for x in os.environ.get("ONLY", "").split(",") if x.strip()]
    if os.environ.get("NBA_ONLY") == "1" and not only:
        only = ["basketball_nba"]
    nba_only = bool(only)   # a quick pre-tip refresh of just these sports
    wanted = []
    for pat in (only if only else SPORTS):  # named sports first, so wildcards never starve them of credits
        if not pat.endswith("*") and pat in active and pat not in wanted:
            wanted.append(pat)
    for pat in ([] if nba_only else SPORTS):
        if pat.endswith("*"):
            wanted += [k for k in games if k.startswith(pat[:-1]) and k not in wanted]

    # ---- game markets ----
    events = []
    for sk in wanted:
        data = api.try_get(sk, f"/sports/{sk}/odds", regions="au", markets=MARKETS,
                           oddsFormat="decimal", dateFormat="iso")
        for ev in data or []:
            ev["sport_title"] = active.get(sk, ev.get("sport_title"))
            events.append(ev)
        # sharp reference price (Pinnacle): used only for the fair price, never shown as a bookie to bet
        if data and sharp_for(sk, SHARP_SPORTS):
            sharp = api.try_get(f"{sk} {SHARP_BOOK}", f"/sports/{sk}/odds", bookmakers=SHARP_BOOK, markets=MARKETS,
                                oddsFormat="decimal", dateFormat="iso") or []
            by_id = {e["id"]: e for e in sharp}
            for ev in data:
                sb = [b for b in by_id.get(ev["id"], {}).get("bookmakers", []) if b["key"] == SHARP_BOOK]
                if sb:
                    ev["sharp"] = sb[0]

    # ---- player props (per game; only charged for markets that come back) ----
    old_props = {e["id"]: e for e in (prev.get("props") or {}).get("events", [])}
    fetched = dict((prev.get("props") or {}).get("fetched", {}))
    props = {}
    prop_calls = 0
    inj_sig = injury_sig()
    inj_changed = bool(inj_sig and (prev.get("props") or {}).get("inj_sig") not in (None, inj_sig))
    if inj_changed:
        print("NBA injury report / lineups changed: re-pulling NBA props for games in the next 12h")
    nfl_sig = nfl_injury_sig()
    nfl_changed = bool(nfl_sig and (prev.get("props") or {}).get("nfl_inj_sig") not in (None, nfl_sig))
    if nfl_changed:
        print("NFL injury designations / inactives changed: re-pulling NFL props for games in the next 36h")
    for ev in events:
        sk = ev["sport_key"]
        if sk.startswith("rugbyleague_") and sk not in PROP_MARKETS:   # league comps beyond the NRL (e.g. the World Cup): try scorers
            PROP_MARKETS[sk] = PROP_MARKETS["rugbyleague_nrl"]
            PROP_SPORTS.append(sk)
        if sk not in PROP_SPORTS or sk not in PROP_MARKETS:
            continue
        start = parse(ev["commence_time"])
        if not (NOW < start <= NOW + PROPS_WINDOW):
            if ev["id"] in old_props and start > NOW - KEEP_AFTER_START:
                props[ev["id"]] = old_props[ev["id"]]
            continue
        last = fetched.get(ev["id"])
        news = (inj_changed and sk == "basketball_nba" and start - NOW <= INJ_REFRESH) \
            or (nfl_changed and sk == "americanfootball_nfl" and start - NOW <= NFL_INJ_REFRESH)
        if last and NOW - parse(last) < props_every(start) and ev["id"] in old_props and not news:
            props[ev["id"]] = old_props[ev["id"]]
            continue
        data, n = fetch_props(api, sk, ev)
        prop_calls += n
        if data is not None and sharp_for(sk, SHARP_PROP_SPORTS) and not api.low():
            base = [x for x in (SHARP_BOOK, PROP_BACKUP_BOOK) if x]
            extra = XSHARP_BOOKS if sk in XSHARP_SPORTS else []
            for bks in ([base + extra, base] if extra else [base]):   # call with the test books fails: ask again without them
                books = ",".join(bks)
                sd = api.try_get(f"props {books} {ev['home_team']}", f"/sports/{sk}/events/{ev['id']}/odds",
                                 bookmakers=books, markets=PROP_MARKETS[sk], oddsFormat="decimal", dateFormat="iso")
                prop_calls += 1
                if sd is not None:
                    break
                if bks != base:
                    XSHARP_BOOKS.clear()   # and leave them out for the rest of this run
            xs = [b for b in (sd or {}).get("bookmakers", []) if b["key"] in extra]
            if xs:
                data["xsharp"] = xs
            sb = [b for b in (sd or {}).get("bookmakers", []) if b["key"] == SHARP_BOOK]
            if sb:
                data["sharp"] = sb[0]
            fd = [b for b in (sd or {}).get("bookmakers", []) if PROP_BACKUP_BOOK and b["key"] == PROP_BACKUP_BOOK]
            if fd:
                data["sharp2"] = fd[0]   # fair-price backup only, never shown as a bookie to bet
        if data is None:
            if ev["id"] in old_props:
                props[ev["id"]] = old_props[ev["id"]]
            continue
        fetched[ev["id"]] = TS
        if data.get("bookmakers"):
            data["sport_title"] = ev["sport_title"]
            data["fetched"] = TS
            props[ev["id"]] = data
    fetched = {k: v for k, v in fetched.items() if k in {e["id"] for e in events}}

    # ---- history ----
    hist = (prev.get("history") or {}).get("events", {})
    for ev in events:
        record(hist, ev)
        if ev.get("sharp"):
            record_bookies(hist, ev)   # game markets with a Pinnacle price: sharp-move alerts need its history
    for ev in props.values():
        if ev.get("fetched") == TS:
            record(hist, ev)
            record_bookies(hist, ev)
    if nba_only:   # pre-tip refresh: every other sport keeps its last odds + props unchanged
        keep_from = NOW - KEEP_AFTER_START
        prev_o = (prev.get("odds") or {}).get("events", [])
        events += [e for e in prev_o if e.get("sport_key") not in wanted and parse(e["commence_time"]) > keep_from]
        for i, e in old_props.items():
            if e.get("sport_key") not in wanted and i not in props and parse(e["commence_time"]) > keep_from:
                props[i] = e
                if i in (prev.get("props") or {}).get("fetched", {}):
                    fetched[i] = prev["props"]["fetched"][i]
        wanted = sorted(set(wanted) | set((prev.get("odds") or {}).get("sports_checked") or []))
    cutoff = NOW - KEEP_AFTER_START
    hist = {i: e for i, e in hist.items() if parse(e["commence_time"]) > cutoff}

    # ---- horse racing: raw Betfair pull uploaded from a computer in Australia (racing/racing.enc.json) ----
    racing = prev.get("racing")
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import fetch_racing, picks as _pk
        rp = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "racing", "racing.enc.json")
        ak = os.environ.get("ODDS_ALERTS_KEY", "").strip()
        if os.path.exists(rp) and ak:
            raw = _pk.decrypt_with_key(json.load(open(rp)), ak)
            if NOW - parse(raw["fetched"]) < timedelta(hours=6):
                racing = fetch_racing.process(raw, prev.get("racing"), TS)
                print(f"racing: {len(racing['races'])} races from {raw['fetched']}")
            else:
                print("racing: upload is stale, keeping previous")
    except Exception as e:
        print("racing failed:", type(e).__name__, e)

    # ---- NBA availability (injury report + confirmed starters from the NBA alerts feed) ----
    avail = None
    try:
        import injuries
        avail = injuries.Availability()
        print(f"availability: {len(avail.inj)} on injury report, {len(avail.confirmed)} confirmed lineups"
              if avail.ok else "availability: no injury/lineup data found")
        if not avail.ok:
            avail = None
    except Exception as e:
        print("availability failed:", type(e).__name__, e)

    # ---- NBA player game logs (BALLDONTLIE, licensed: NBA_STATS_KEY secret) for the players with props ----
    stats = prev.get("stats") or {}
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import player_stats
        nba, note = player_stats.update(stats.get("nba"), list(props.values()), NOW, TS,
                                        extra=(avail.out_names + avail.back_names) if avail else ())
        stats = {**stats, "nba": nba}
        print("player stats:", note)
    except Exception as e:
        print("player stats failed:", type(e).__name__, e)

    # ---- NBA role + matchup context: pace, what each defence gives up by position, usage (BALLDONTLIE) ----
    try:
        import matchups
        ctx, note = matchups.update(stats.get("ctx"), stats.get("nba") or {}, NOW, TS)
        stats = {**stats, "ctx": ctx}
        print("matchups:", note)
    except Exception as e:
        print("matchups failed:", type(e).__name__, e)

    # ---- NBL player game logs (API-Sports Pro: APISPORTS_KEY secret) ----
    try:
        import nbl_stats
        nblst, note = nbl_stats.update(stats.get("nbl"), list(props.values()), NOW, TS)
        stats = {**stats, "nbl": nblst}
        print("NBL stats:", note)
        if nblst.get("raw"):
            with open(os.path.join(OUT, "nbl_players.json"), "w") as f:   # public: names + team only
                json.dump(nbl_stats.player_list(nblst, TS), f, separators=(",", ":"))
    except Exception as e:
        print("NBL stats failed:", type(e).__name__, e)

    # ---- NFL player game logs (BALLDONTLIE NFL GOAT: same NBA_STATS_KEY secret) ----
    try:
        import nfl_stats
        nflst, note = nfl_stats.update(stats.get("nfl"), list(props.values()), NOW, TS)
        stats = {**stats, "nfl": nflst}
        print("NFL stats:", note)
        if nflst.get("players"):
            with open(os.path.join(OUT, "nfl_players.json"), "w") as f:   # public: names + team only
                json.dump(nfl_stats.player_list(nflst, TS), f, separators=(",", ":"))
    except Exception as e:
        print("NFL stats failed:", type(e).__name__, e)

    # ---- Betfair Hub prediction models (rated prices + predicted scores): a second opinion on game markets ----
    bfm = prev.get("bfmodel")
    try:
        import betfair_models
        bfm, note = betfair_models.update(bfm, events, NOW)
        print(note)
    except Exception as e:
        print("betfair models failed:", type(e).__name__, e)
    rratings = prev.get("rratings")
    try:   # racing: Betfair Hub rated prices for horses + greyhounds
        rratings, note = betfair_models.racing_update(rratings, NOW)
        print(note)
    except Exception as e:
        print("betfair models failed:", type(e).__name__, e)

    sgms = []
    # ---- hot stats for the free public page (unencrypted on purpose: odds-data/hot.json) ----
    try:
        import hot
        hj = hot.build(list(props.values()), stats.get("nba") or {}, NOW, TS,
                       out=set(avail.out_names) if avail else set(),
                       ctx=stats.get("ctx"), games=events, avail=avail,
                       back=set(avail.back_names) if avail else set())
        legs = hj.pop("_legs", [])
        if (stats.get("nbl") or {}).get("players"):
            hn = hot.build(list(props.values()), stats["nbl"], NOW, TS, sport="basketball_nbl")
            hj["items"] += hn["items"]
            hj["value"] = sorted(hj["value"] + hn["value"], key=lambda x: -x["value"])
            hj["cold"] += hn["cold"]
            legs += hn.pop("_legs", [])
            print(f"hot stats NBL: {len(hn['items'])} props, {len(hn['value'])} value")
        if (stats.get("nfl") or {}).get("players"):
            nouts = nfl_outs()
            hf = hot.build(list(props.values()), stats["nfl"], NOW, TS, sport="americanfootball_nfl", games=events,
                           out=set(nouts))
            if nouts:   # an out / inactive player's own props come off every list
                from player_stats import norm as _pn
                gone = {_pn(n) for n in nouts}
                for lst in ("items", "value", "cold", "news"):
                    hf[lst] = [it for it in hf.get(lst) or [] if _pn(it.get("player")) not in gone]
            hf.pop("_legs", None)   # the SGM builder is basketball only
            hj["items"] += hf["items"]
            hj["value"] = sorted(hj["value"] + hf["value"], key=lambda x: -x["value"])
            hj["cold"] += hf["cold"]
            hj["news"] = (hj.get("news") or []) + (hf.get("news") or [])
            print(f"hot stats NFL: {len(hf['items'])} props, {len(hf['value'])} value")
        if avail:   # drop Out/Doubtful players, flag Questionable / not starting
            for lst in ("items", "value", "cold", "news"):
                keep = []
                for it in hj.get(lst) or []:
                    if it.get("lg") in ("NBL", "NFL"):   # this injury feed is NBA only (NFL is checked below)
                        keep.append(it)
                        continue
                    a = avail.check(it.get("player"), it.get("team"))
                    if a["drop"]:
                        continue
                    if a["flag"]:
                        it["inj"] = a["flag"]
                    if a["start"]:
                        it["starting"] = True
                    keep.append(it)
                hj[lst] = keep
            legs = [l for l in legs if l.get("lg") == "NBL" or not avail.check(l.get("player"), l.get("team"))["drop"]]
        try:   # sharp moves on the value props: did Pinnacle / FanDuel just move toward this side? (picks.sharp_move)
            import picks as _pk
            for it in hj.get("value") or []:
                if it.get("msrc") in ("pin", "fd") and it.get("mkt") and it.get("ev") and it.get("desc"):
                    sm = _pk.sharp_move(hist, it["ev"], it["mk"], it["desc"], "Over", it["point"],
                                        round(1 / it["mkt"], 3), None, it["price"], NOW)
                    if sm:
                        it["steam"] = sm
        except Exception as e:
            print("sharp moves (hot) failed:", type(e).__name__, e)
        try:   # tipster-style write-up per prop, built only from the numbers above (writeup.py)
            import writeup
            for lst in ("items", "value", "cold", "news"):
                for it in hj.get(lst) or []:
                    it["why"] = writeup.writeup(it)
        except Exception as e:
            print("write-ups failed:", type(e).__name__, e)
        try:   # who's out or in doubt on his team, and how he goes without them (value_alerts.py holds props on it)
            import teammates
            print(f"teammates: checked {sum(teammates.annotate(hj.get(k), stats.get('nba') or {}, avail) for k in ('value', 'news'))} hot props")
            nl = (nfl_outs(), nfl_questionable())
            print(f"teammates: checked {sum(teammates.annotate(hj.get(k), stats.get('nfl') or {}, None, 'americanfootball_nfl', nl) for k in ('value', 'news'))} NFL hot props")
        except Exception as e:
            print(f"::warning::teammate check (hot) failed: {type(e).__name__} {e}")
        try:   # NBL box scores stopped updating (e.g. API-Sports plan lapsed): value_alerts.py holds NBL props till they're back
            nu = (stats.get("nbl") or {}).get("updated")
            if nu and (NOW - datetime.fromisoformat(str(nu).replace("Z", "+00:00"))).total_seconds() > 24 * 3600:
                hj["stale"] = {"basketball_nbl": nu}
                print(f"::warning::NBL stats haven't updated since {nu}: NBL prop alerts are off")
        except Exception as e:
            print("NBL stale check failed:", type(e).__name__, e)
        with open(os.path.join(OUT, "hot.json"), "w") as f:
            json.dump(hj, f, separators=(",", ":"))
        print(f"hot stats: {len(hj['items'])} props")
        print(f"news edge: {len(hj.get('news') or [])} props ({', '.join(n['player'] + ' (' + n['news']['n'] + ' out)' for n in hj.get('news') or [])})")
        try:
            import sgm
            sgms = sgm.build(legs)
            print(f"value SGMs: {len(sgms)}")
        except Exception as e:
            print("SGM builder failed:", type(e).__name__, e)
    except Exception as e:
        print("hot stats failed:", type(e).__name__, e)

    # ---- Odds Fantasy: today's/tomorrow's player pools + multipliers (scripts/fantasy.py syncs them to Supabase) ----
    try:
        import fantasy
        fj = fantasy.build_pool(list(props.values()), events, stats.get("nba") or {}, NOW, TS, avail=avail)
        with open(fantasy.POOL_FILE, "w") as f:
            json.dump(fj, f, separators=(",", ":"))
        print("fantasy pools:", ", ".join(f"{r['id']} {len(r['pool'])}" for r in fj["rounds"]) or "none")
    except Exception as e:
        print("fantasy pool failed:", type(e).__name__, e)

    # ---- main prop lines for the members' Live page (lines only, encrypted with the page password) ----
    try:
        import lines
        lj = lines.build(list(props.values()), NOW, TS)
        with open(os.path.join(OUT, "lines.json"), "w") as f:
            json.dump(encrypt(lj), f, separators=(",", ":"))
        print(f"prop lines: {sum(len(g['players']) for g in lj['games'])} players in {len(lj['games'])} games")
    except Exception as e:
        print("prop lines failed:", type(e).__name__, e)

    # ---- a write-up for every main prop line, both sides, for the odds page's "Why" (writeup.py) ----
    cases = {}
    try:
        import writeup
        cases = writeup.all_cases(list(props.values()), {"basketball_nba": stats.get("nba") or {}, "basketball_nbl": stats.get("nbl") or {},
                                                        "americanfootball_nfl": stats.get("nfl") or {}}, ctx=stats.get("ctx"), games=events)
        print(f"prop write-ups: {len(cases)}")
    except Exception as e:
        print("prop write-ups failed:", type(e).__name__, e)

    bundle = {
        "bfmodel": bfm,
        "rratings": rratings,
        "cases": cases,
        "stats": stats,
        "sgm": {"updated": TS, "items": sgms},
        "racing": racing,
        "avail": {"updated": avail.updated, "nba": avail.map(),
                  "starters": sorted(avail.starters)} if avail else None,
        "odds": {
            "updated": TS,
            "credits_remaining": api.remaining,
            "credits_used": api.used,
            "sports_checked": wanted,
            "errors": api.errors,
            "events": sorted(events, key=lambda e: e["commence_time"]),
        },
        "props": {
            "events": sorted(props.values(), key=lambda e: e["commence_time"]),
            "fetched": fetched,
            "inj_sig": inj_sig or (prev.get("props") or {}).get("inj_sig"),
            "nfl_inj_sig": nfl_sig or (prev.get("props") or {}).get("nfl_inj_sig"),
        },
        "history": {"updated": TS, "events": hist},
    }
    with open(os.path.join(OUT, "data.json"), "w") as f:
        json.dump(encrypt(bundle), f)

    # ---- daily picks for the Claude alert (encrypted with a separate key) ----
    alerts_key = os.environ.get("ODDS_ALERTS_KEY", "").strip()
    if alerts_key:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import picks
        summary = picks.compute(events, list(props.values()), hist, NOW)
        if avail:   # NBA player props: same availability rules as Hot stats
            keep = []
            for o in summary["overlays"]:
                if o.get("sport") == "NBA" and re.search(r" (Over|Under|Yes)\b", o["pick"]):
                    a = avail.check(re.split(r" (?:Over|Under|Yes)\b", o["pick"])[0])
                    if a["drop"]:
                        continue
                    if a["flag"]:
                        o["inj"] = a["flag"]
                keep.append(o)
            summary["overlays"] = keep
        try:   # NFL player props: same idea, from the NFL designations + inactives
            summary["overlays"] = nfl_availability(summary["overlays"], nfl_outs(), nfl_questionable())
        except Exception as e:
            print(f"::warning::NFL availability check failed: {type(e).__name__} {e}")
        try:   # the case for each overlay (writeup.py): full write-up for NBA/NBL props, short one otherwise
            import writeup
            sbs = {"basketball_nba": stats.get("nba") or {}, "basketball_nbl": stats.get("nbl") or {},
                   "americanfootball_nfl": stats.get("nfl") or {}}
            for o in summary["overlays"]:
                o["why"] = writeup.overlay_writeup(o, sbs)
                try:
                    m = betfair_models.check(o, bfm) if bfm else None   # Betfair Hub model's view (game markets)
                except Exception:
                    m = None
                if m:
                    o["model"] = m
                    o["why"] += "\n\n🤖 Model: " + m["why"]
        except Exception as e:
            print("overlay write-ups failed:", type(e).__name__, e)
        try:   # same teammate check for the odds-tracker props
            import teammates
            print(f"teammates: checked {teammates.annotate(summary['overlays'], stats.get('nba') or {}, avail)} odds-tracker props")
            nl = (nfl_outs(), nfl_questionable())
            print(f"teammates: checked {teammates.annotate(summary['overlays'], stats.get('nfl') or {}, None, 'americanfootball_nfl', nl)} NFL odds-tracker props")
        except Exception as e:
            print(f"::warning::teammate check (overlays) failed: {type(e).__name__} {e}")
        try:   # racing value: Betfair back price over the Hub's rated price (needs a fresh racing upload)
            summary["racing_value"] = betfair_models.racing_value(rratings, racing, NOW)
            summary["race_tops"] = betfair_models.racing_tops(rratings, NOW)
            print(f"racing value: {len(summary['racing_value'])}")
        except Exception as e:
            print("racing value failed:", type(e).__name__, e)
        summary.update({"generated": TS, "credits_remaining": api.remaining, "errors": api.errors})
        with open(os.path.join(OUT, "picks.json"), "w") as f:
            json.dump(picks.encrypt_with_key(summary, alerts_key), f)
        print(f"picks: {len(summary['overlays'])} overlays, {len(summary['arbs'])} arbs, "
              f"{len(summary['steamers'])} steamers")
    print(f"{len(events)} games across {len(wanted)} sports; props for {len(props)} games "
          f"({prop_calls} prop calls this run); credits remaining: {api.remaining}")
    print(f"sharp ({SHARP_BOOK}): {sum(1 for e in events if e.get('sharp'))} games, "
          f"{sum(1 for e in props.values() if e.get('sharp'))} prop games"
          + (f", {PROP_BACKUP_BOOK} backup: {sum(1 for e in props.values() if e.get('sharp2'))} prop games" if PROP_BACKUP_BOOK else ""))
    for e in api.errors:
        print("WARN", e)


if __name__ == "__main__":
    main()
