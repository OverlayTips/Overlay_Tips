"""NBA confirmed-lineup + injury alerts, pushed to Jayden's phone with the ntfy app.

Runs on GitHub's servers every ~10 min during the Aussie morning/arvo (see .github/workflows/nba-alerts.yml).
Each run:
  1. pulls today's NBA games (US date), projected lineups and the injury report from BALLDONTLIE (GOAT tier)
  2. writes lineups.json for the website (lineups-data branch)
  3. compares them with what it saw last run (state.json on the alerts-state branch)
  4. sends ONE push with whatever changed: lineups that just got confirmed, and injury status changes
     for players on teams playing today. Each push has an "Open Discord" button,
     ready to forward to the Overlay group.
  5. posts the same news to #nba-lineups in the Discord (confirmed starters with positions, then injuries)

Env:
  NBA_STATS_KEY   BALLDONTLIE key (secret, never printed)
  NTFY_TOPIC      ntfy topic name (secret: anyone who knows it can read/post to it)
  STATE           path to state.json (read + rewritten)
  DISCORD_BOT_TOKEN, DISCORD_GUILD_ID   optional: post to #nba-lineups too
  TEST=1          send a test push and exit
Usage: python scripts/nba_alerts.py
"""
import json
import re, os, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

API = "https://api.balldontlie.io/v1"
KEY = os.environ.get("NBA_STATS_KEY", "").strip()
TOPIC = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("NTFY_TOPIC", ""))  # drop stray chars from copy-paste
STATE = os.environ.get("STATE", "state.json")
ET, SYD = ZoneInfo("America/New_York"), ZoneInfo("Australia/Sydney")
FOOT = "Overlay Tips | 18+ Gamble responsibly"
ORDER = {"Out": 0, "Doubtful": 1, "Questionable": 2, "Day-To-Day": 3, "Probable": 4}


def api(path, params=()):
    url = f"{API}{path}" + ("?" + urllib.parse.urlencode(list(params)) if params else "")
    req = urllib.request.Request(url, headers={"Authorization": KEY, "Accept": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:
                time.sleep(5 * (attempt + 1)); continue
            raise RuntimeError(f"{path}: HTTP {e.code}") from None


def pages(path, params=(), limit=20):
    cursor, out = None, []
    for _ in range(limit):
        p = list(params) + [("per_page", 100)] + ([("cursor", cursor)] if cursor else [])
        j = api(path, p)
        out += j.get("data") or []
        cursor = (j.get("meta") or {}).get("next_cursor")
        if not cursor:
            break
    return out


def push(title, lines, tags="basketball"):
    if not TOPIC:
        return
    body = "\n".join(lines)
    msg = {"topic": TOPIC, "title": title, "message": body,
            "tags": tags.split(","),
           "actions": [{"action": "view", "label": "Open Discord",
                        "url": "https://overlay.tips/discord.html", "clear": False}]}
    req = urllib.request.Request("https://ntfy.sh/", data=json.dumps(msg).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
    except urllib.error.HTTPError as e:
        ok = bool(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", TOPIC))
        print(f"::error::ntfy {e.code}: {e.read()[:300]!r} (topic valid format: {ok}, length {len(TOPIC)})")
        raise


REFRESH_BEFORE = 120   # minutes before tip: a lineup confirming inside this window triggers an NBA odds refresh
REFRESH_GAP = 40       # minutes between refreshes (Odds API credits)


def refresh_odds():
    """Start the 'Update odds' workflow in NBA-only mode (needs GH_TOKEN with actions: write)."""
    tok, repo = os.environ.get("GH_TOKEN", ""), os.environ.get("GITHUB_REPOSITORY", "")
    if not tok or not repo:
        return False
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/actions/workflows/odds.yml/dispatches",
                                 data=json.dumps({"ref": "main", "inputs": {"nba_only": "true"}}).encode(),
                                 headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
        print("lineups confirmed before tip: NBA odds refresh started")
        return True
    except urllib.error.HTTPError as e:
        print(f"::warning::couldn't start odds refresh: {e.code} {e.read()[:200]!r}")
        return False


def sydtime(iso):
    try:
        t = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(SYD)
        return t.strftime("%-I:%M%p").lower()
    except Exception:
        return ""


def pname(p):
    return f"{p.get('first_name', '')} {p.get('last_name', '')}".strip()


def short(p):
    return p.get("last_name") or pname(p)


def write_site(day, games, lineups, injuries):
    """lineups.json for the website's Lineups page (published to the lineups-data branch)."""
    by = {}
    for lu in lineups:
        k = (lu.get("game_id"), lu.get("team_id"))
        if lu.get("status") == "confirmed" or k not in by:
            by[k] = lu

    def side(g, t):
        lu = by.get((g.get("id"), t.get("id"))) or {}
        st = lu.get("status") or ""
        inj = sorted(({"n": x["n"], "s": x["s"], "r": x["r"] if x["s"] == "Out" else "", "d": x["d"]}
                      for x in injuries.values() if x.get("t") == t.get("id")),
                     key=lambda x: (ORDER.get(x["s"], 9), x["n"]))
        return {"abbr": t.get("abbreviation") or "", "name": t.get("full_name") or t.get("name") or "",
                "status": "confirmed" if st == "confirmed" else ("projected" if lu else ""),
                "starters": [{"n": pname(x.get("player") or {}),
                              "pos": x.get("position") or (x.get("player") or {}).get("position") or ""}
                             for x in lu.get("lineup") or []],
                "injuries": inj}

    out = {"updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "date": day,
           "games": [{"tip": g.get("datetime") or "", "status": g.get("status") or "",
                      "away": side(g, g.get("visitor_team") or {}), "home": side(g, g.get("home_team") or {})}
                     for g in sorted(games, key=lambda g: g.get("datetime") or "")]}
    path = os.path.join(os.path.dirname(STATE) or ".", "lineups.json")
    json.dump(out, open(path, "w"), separators=(",", ":"))


def write_players():
    """players.json: every active NBA player, for the bet tracker's name search. Once per run is plenty."""
    path = os.path.join(os.path.dirname(STATE) or ".", "players.json")
    if os.path.exists(path):
        return
    out = []
    for p in pages("/players/active", limit=12):
        n = pname(p)
        if n:
            out.append({"n": n, "t": (p.get("team") or {}).get("abbreviation") or ""})
    out.sort(key=lambda x: x["n"])
    if len(out) > 100:   # don't publish a half-empty list if the API hiccups
        json.dump({"updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "players": out},
                  open(path, "w"), separators=(",", ":"))


def merge_official(new, day, playing):
    """Lay the NBA's own injury report over BDL's (BDL misses late game-day adds). Edits `new` in place."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from injuries import key
    import nba_official_injuries as off
    rep = off.latest(day, key)
    if not rep:
        return
    by_key = {key(x["n"]): pid for pid, x in new.items()}
    roster = None
    for k, x in rep.items():
        if k == "_url":
            continue
        pid = by_key.get(k)
        if pid:   # BDL knows him: official status wins
            if new[pid]["s"] != x["s"]:
                new[pid]["s"], new[pid]["d"] = x["s"], (x["d"] + " (NBA report)")[:140]
            continue
        if x["s"] == "Available":
            continue
        if roster is None:   # name -> (id, team) for today's teams, only fetched if we need it
            roster = {}
            try:
                for p in pages("/players/active", limit=12):
                    tid = (p.get("team") or {}).get("id")
                    if tid in playing:
                        roster[key(pname(p))] = (str(p["id"]), tid, pname(p))
            except Exception as e:
                print(f"::warning::roster for NBA report: {e}")
        hit = roster.get(k)
        if hit:
            new[hit[0]] = {"n": hit[2], "t": hit[1], "s": x["s"], "r": "", "d": (x["d"] + " (NBA report)")[:140]}
        else:
            print(f"NBA report: couldn't match {x['n']}")


def _clock_secs(t):
    m = re.search(r"(\d{1,2}):(\d{2})", str(t or ""))
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def starter_check(games, all_lineups, teams, dnp_sent):
    """Once a game is ~3 min in, flag any 'confirmed' starter with 0 minutes. Appends to dnp_sent."""
    if not games:
        return []
    try:
        boxes = api("/box_scores/live").get("data") or []
    except Exception as e:
        print(f"::warning::live box scores: {e}")
        return []
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from injuries import key
    out = []
    for b in boxes:
        per, left = b.get("period") or 0, _clock_secs(b.get("time"))
        if per < 1 or (per == 1 and (left is None or left > 9 * 60)):
            continue   # too early to tell
        for side in ("home_team", "visitor_team"):
            t = b.get(side) or {}
            mins = {key(pname(p.get("player") or {})): str(p.get("min") or "0") for p in t.get("players") or []}
            if not mins:
                continue
            for lu in all_lineups:
                if lu.get("team_id") != t.get("id") or lu.get("status") != "confirmed":
                    continue
                for x in lu.get("lineup") or []:
                    pl = x.get("player") or {}
                    k, tag = key(pname(pl)), f"{t.get('id')}-{pl.get('id')}"
                    if tag in dnp_sent or mins.get(k, "0") not in ("", "0", "00", "0:00", "00:00"):
                        continue
                    dnp_sent.append(tag)
                    out.append(f"❌ {pname(pl)} ({teams.get(t.get('id'), '?')}): listed starter but hasn't played. "
                               "Likely scratched, check your bets")
    return out


DISC_FOOT = "-# Overlay Wire · 18+ · Gamble responsibly · 1800 858 858"


def discord_post(lineups, injuries):
    """#nba-lineups: one message for confirmed starters, one for injury news (keeps each under Discord's 2000 cap)."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import discord_post as dp
        if not dp.enabled():
            return
        url = "https://overlay.tips/lineups.html"
        if lineups:
            title = "🏀 NBA confirmed starters" + (f": {lineups[0].split('**')[1]}" if len(lineups) == 1 else "")
            for i in range(0, len(lineups), 6):   # ~6 teams per message
                dp.send("nba-lineups", title, ("\n\n" if len(lineups) > 1 else "\n").join(lineups[i:i + 6]).split("\n"), url, DISC_FOOT)
        if injuries:
            dp.send("nba-lineups", "🚑 NBA injury update", injuries, url, DISC_FOOT)
    except Exception as e:
        print(f"::warning::discord lineups post failed: {e}")


def main():
    if not TOPIC:   # phone alerts not set up: still build the website's lineups page
        print("::warning::Add the NTFY_TOPIC secret to start sending alerts")
    if os.environ.get("TEST") == "1" and TOPIC:
        push("Overlay alerts are working ✅", ["You'll get NBA confirmed lineups + injury news here.",
                                               "Tap 'Open Discord' on any alert to jump to the server."])
        print("test push sent"); return
    if not KEY:
        sys.exit("NBA_STATS_KEY not set")

    try:
        state = json.load(open(STATE))
    except Exception:
        state = {}
    first_run = "injuries" not in state
    day = datetime.now(ET).strftime("%Y-%m-%d")      # US game date (Aussie morning = US evening)

    games = api("/games", [("dates[]", day), ("per_page", 100)]).get("data") or []
    all_lineups = pages("/projected_lineups", [("dates[]", day)]) if games else []
    teams, opp, tip, tipdt = {}, {}, {}, {}
    for g in games:
        h, v = g.get("home_team") or {}, g.get("visitor_team") or {}
        for a, b, at in ((h, v, "vs"), (v, h, "@")):
            if a.get("id"):
                teams[a["id"]] = a.get("abbreviation") or a.get("name") or "?"
                opp[a["id"]] = f"{at} {b.get('abbreviation', '?')}"
                tip[a["id"]] = sydtime(g.get("datetime") or "")
                try:
                    tipdt[a["id"]] = datetime.fromisoformat((g.get("datetime") or "").replace("Z", "+00:00"))
                except ValueError:
                    pass
    playing = set(teams)

    # ---- confirmed lineups ----
    sent = state.get("lineups", {}) if state.get("day") == day else {}
    lineup_lines, disc_lineups, pretip = [], [], False
    if games:
        for lu in all_lineups:
            if lu.get("status") != "confirmed":
                continue
            k = f"{lu.get('game_id')}-{lu.get('team_id')}"
            names = [short(x.get("player") or {}) for x in lu.get("lineup") or []]
            sig = ",".join(names)
            if sent.get(k) == sig:
                continue
            tid = lu.get("team_id")
            head = f"{teams.get(tid, '?')} {opp.get(tid, '')}".strip() + (f" ({tip[tid]})" if tip.get(tid) else "")
            change = " (CHANGED)" if k in sent else ""
            lineup_lines.append(f"✅ {head}{change}: {', '.join(names)}")
            starters = [pname(x.get("player") or {}) + (f" ({pos})" if (pos := x.get("position") or (x.get("player") or {}).get("position")) else "")
                        for x in lu.get("lineup") or []]
            disc_lineups.append(f"✅ **{head}**{' ⚠️ CHANGED' if change else ''}\n" + " · ".join(starters))
            sent[k] = sig
            t0 = tipdt.get(tid)
            if t0 and timedelta(0) < t0 - datetime.now(timezone.utc) <= timedelta(minutes=REFRESH_BEFORE):
                pretip = True

    # ---- injuries (whole league, so tomorrow's teams are already known; only alert for today's) ----
    old = state.get("injuries", {})
    new, inj_lines = {}, []
    for r in pages("/player_injuries"):
        p = r.get("player") or {}
        if not p.get("id"):
            continue
        new[str(p["id"])] = {"n": pname(p), "t": p.get("team_id"), "s": r.get("status") or "",
                             "r": r.get("return_date") or "", "d": (r.get("description") or "")[:140]}
    merge_official(new, day, playing)
    if not first_run:
        changes = []
        for pid, x in new.items():
            o = old.get(pid)
            if x["t"] not in playing or (o and o["s"] == x["s"]):
                continue
            was = f" (was {o['s']})" if o else ""
            ret = f", return {x['r']}" if x["r"] and x["s"] == "Out" else ""
            changes.append((ORDER.get(x["s"], 9), f"🚑 {x['n']} ({teams.get(x['t'], '?')}): {x['s']}{was}{ret}"))
        for pid, o in old.items():
            if pid not in new and o.get("t") in playing:
                changes.append((8, f"🟢 {o['n']} ({teams.get(o['t'], '?')}): off the injury report (was {o['s']})"))
        inj_lines = [l for _, l in sorted(changes)]

    # ---- tip-off check: a "confirmed" starter who isn't on the floor (BDL lineups can be stale) ----
    dnp_sent = state.get("dnp", []) if state.get("day") == day else []
    for line in starter_check(games, all_lineups, teams, dnp_sent):
        inj_lines.insert(0, line)

    # ---- send ----
    if lineup_lines or inj_lines:
        if lineup_lines and inj_lines:
            title = "NBA team news: lineups + injuries"
        elif lineup_lines:
            title = "NBA confirmed starters" if len(lineup_lines) > 1 else "NBA confirmed starters: " + lineup_lines[0][2:].split(": ")[0]
        else:
            title = "NBA injury update" if len(inj_lines) > 1 else "NBA injury: " + inj_lines[0][2:]
        body = lineup_lines + ([""] if lineup_lines and inj_lines else []) + inj_lines
        push(title, body[:40])
        try:   # members' app alerts (web push): Daily card + VIP
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import web_push
            web_push.send("news", "🏀 " + title, [l for l in body if l][:8], "https://overlay.tips/lineups.html", "core")
        except Exception as e:
            print(f"::warning::app push failed: {e}")
        discord_post(disc_lineups, inj_lines)

    write_site(day, games, all_lineups, new)
    try:
        write_players()
    except Exception as e:
        print(f"::warning::player list skipped: {e}")

    # ---- lineups just confirmed before tip-off: refresh NBA odds so the value picks use them ----
    last = state.get("odds_refresh", "")
    if pretip and (not last or datetime.now(timezone.utc) - datetime.fromisoformat(last) >= timedelta(minutes=REFRESH_GAP)):
        if refresh_odds():
            last = datetime.now(timezone.utc).isoformat()

    # poll every 2 min from 75 min before a tip-off until it starts (late scratches), else every 5
    now = datetime.now(timezone.utc)
    soon = any(timedelta(minutes=-5) < t - now <= timedelta(minutes=75) for t in tipdt.values())
    with open(os.path.join(os.path.dirname(STATE) or ".", "sleep"), "w") as f:
        f.write("120" if soon else "300")

    state = {"day": day, "lineups": sent, "injuries": new, "odds_refresh": last, "dnp": dnp_sent,
             "updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    json.dump(state, open(STATE, "w"), separators=(",", ":"))
    print(f"{day}: {len(games)} games, {len(lineup_lines)} lineup alerts, {len(inj_lines)} injury alerts"
          + (" (first run: injuries seeded, nothing sent)" if first_run else ""))


if __name__ == "__main__":
    main()
