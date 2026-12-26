"""The image card on each player prop alert in Discord: bet, both AIs' calls, numbers, matchup, both sides, record.

facts(data, it, lineups, record) -> dict or None     render(facts, path) -> True if a PNG was written
attach(it, data, lineups, record) puts it on every Discord message of a live_prices.py item, once per message.

Every number comes from our own stats, odds or bet log. Anything we don't have is left off, never filled in: no AI
"confidence" (they don't give one), and the AI record is counted from settled bets. Display only.
Drawn with the Chrome that's already on GitHub's runners (CHROME env to override); no Chrome = no card.
"""
import html, json, os, shutil, subprocess, tempfile, time, urllib.error, urllib.request, uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import detail, discord_post, hot, injuries, matchups
from writeup import _ord, POS

ROOT = Path(__file__).resolve().parent.parent
MEL = ZoneInfo("Australia/Melbourne")
MAX_PER_RUN = int(os.environ.get("CARDS_PER_RUN", "6"))   # keeps the odds run quick
MAX_WAIT = 60   # seconds a run may spend waiting on Discord's rate limit; the rest of the cards go next run
_done, _waited = 0, 0.0


class Busy(Exception):
    """Discord's rate limit: not the card's fault, so it isn't counted as a failure."""


_avg = lambda xs: sum(xs) / len(xs)
_t = lambda s: datetime.fromisoformat(s.replace("Z", "+00:00"))


def ai(p):
    """What the AIs said about this alert, for live_prices.add to keep: calls, reasons, the case against."""
    da = p.get("da") or {}
    g, db = da.get("ai") or {}, da.get("debate") or {}
    c, rp = db.get("claude") or {}, db.get("reply") or {}
    out = {"against": [str(x) for x in da.get("points") or []][:4]}
    if g.get("verdict"):
        flip = rp.get("verdict") and rp["verdict"] != g["verdict"]
        out["gemini"] = [rp["verdict"] if flip else g["verdict"], (rp.get("text") if flip else g.get("why")) or "", bool(flip)]
    if c.get("verdict"):
        out["claude"] = [c["verdict"], c.get("why") or "", False]
    if db.get("final"):
        out["final"] = db["final"]
    return out


def ai_record(record):
    """[(name, right, settled)] + (times agreed, debates): right = BACK that won or PASS that lost."""
    g = {x["name"]: x for x in (record or {}).get("gemini") or []}
    rows = []
    for n in ("Claude", "Gemini"):
        b, p = g.get(f"{n} said BACK", {}), g.get(f"{n} said PASS", {})
        right = b.get("w", 0) + p.get("l", 0)
        rows.append((n, right, right + b.get("l", 0) + p.get("w", 0)))
    n = {k: g.get(f"Debate: {v}", {}).get("n", 0) for k, v in (("b", "both BACK"), ("p", "both PASS"), ("s", "split call"))}
    return [r for r in rows if r[2]], (n["b"] + n["p"], sum(n.values()))


def facts(data, it, lineups=None, record=None):
    mk, pt, side = it["mk"].replace("_alternate", ""), it.get("point"), it.get("side")
    if not it.get("desc") or not isinstance(pt, (int, float)) or side not in ("Over", "Under"):
        return None
    ev = next((e for s in ("props", "odds") for e in ((data.get(s) or {}).get("events") or []) if e["id"] == it["ev"]), None)
    if not ev:
        return None
    sk, allst = ev.get("sport_key"), data.get("stats") or {}
    lg = {"basketball_nba": "NBA", "basketball_nbl": "NBL", "americanfootball_nfl": "NFL"}.get(sk)
    stats = allst.get((lg or "").lower()) or {}
    p = (stats.get("players") or {}).get((stats.get("by") or {}).get(it["desc"], ""))
    ST = hot.NFL_STAT if lg == "NFL" else hot.STAT
    if not p or mk not in ST:
        return None
    label, f = ST[mk]
    teams = stats.get("teams") or {}
    home, away, team = teams.get(ev["home_team"]), teams.get(ev["away_team"]), p.get("team")
    start = _t(it["start"])
    before = (start - timedelta(hours=9)).date().isoformat() if lg != "NBL" else it["start"][:10]
    gs, moved = hot.team_games(p, [g for g in p.get("g", []) if g[3] > 0 and g[0] < before], home, away, sk)
    gs = hot.clean_games(gs, sk, p.get("pos"))
    if len(gs) < 3:
        return None
    v, hit = [f(g) for g in gs], (lambda x: x < pt if side == "Under" else x > pt)
    l5, n5, na = v[:5], len(v[:5]), len(v)
    r = lambda xs: f"{sum(map(hit, xs))}/{len(xs)}"
    rows = [[label, f"{_avg(l5):.1f}", f"{_avg(v):.1f}", f"{pt:g}"]]
    if lg != "NFL":
        m5, ma = _avg([g[3] for g in gs[:5]]), _avg([g[3] for g in gs])
        rows.append(["Minutes", f"{m5:.1f}", f"{ma:.1f}", ""])
    rows.append([f"{side} {pt:g} landed", r(l5), r(v), ""])
    opp = next((a for a in (home, away) if a and a != team), None)
    oname = ev["away_team"] if team == home else ev["home_team"]
    ctx, pro, con = [], [], list((it.get("ai") or {}).get("against") or [])
    ctx.append(["Venue", "Home" if team == home else "Away" if team == away else "Unknown"])
    if lg == "NBA" and allst.get("ctx") and opp:
        pos = next((x[3] for x in ((stats.get("ids") or {}).get("map") or {}).values() if len(x) > 3 and x[0] == p.get("id")), None)
        mu = matchups.matchup(allst["ctx"], opp, pos, mk)
        if mu:
            most = mu["rank"] <= mu["of"] / 2
            k = mu["rank"] if most else mu["of"] + 1 - mu["rank"]
            ctx.append([f"{oname.split()[-1]} v {POS[mu['pos']]}", f"{_ord(k) + ' ' if k > 1 else ''}{'most' if most else 'fewest'} allowed"])
            if abs(mu["pct"]) >= 4:
                (pro if (mu["pct"] > 0) == (side == "Over") else con).append(
                    f"{oname.split()[-1]} allow {abs(mu['pct'])}% {'more' if mu['pct'] > 0 else 'less'} than average to {POS[mu['pos']]}")
        pc = matchups.pace(allst["ctx"], team, opp)
        if pc is not None:
            ctx.append(["Game pace", "Average" if abs(pc) < 1 else f"{pc:+.1f}%"])
        us = (allst["ctx"].get("usg") or {}).get(str(p.get("id")))
        if us:
            ctx.append(["Season usage", f"{us:g}%"])
    g = detail._game(lineups, home, away, it["start"]) if lg == "NBA" else None
    if g:
        mine = g["home"] if team == home else g["away"]
        if mine.get("starters"):
            st = injuries.key(p.get("n")) in {injuries.key(x.get("n")) for x in mine["starters"]}
            ctx.append(["Role", ("Confirmed " if mine.get("status") == "confirmed" else "Projected ") + ("starter" if st else "bench")])
        out, q = detail._team_news(mine)
        ctx.append([f"{team} out", detail._names(out, 3) or "No one listed"])
    # both sides, by fixed rules
    s15 = v[:15]
    if sum(map(hit, s15)) / len(s15) >= .6:
        pro.insert(0, f"{side} landed in {r(s15)} games")
    d = (_avg(v) - pt) * (1 if side == "Over" else -1)
    (pro if d > 0 else con).append(f"Averages {_avg(v):.1f} against a {pt:g} line")
    if lg != "NFL" and abs(m5 / ma - 1) >= .08:
        up = m5 > ma
        x = f"Minutes {'up' if up else 'down'}: {m5:.0f} over his last 5, {ma:.0f} overall"
        (pro if up == (side == "Over") else con).append(x)
    px, fair = float(it["price"]), it.get("fair")
    edge = round((px / float(fair) - 1) * 100, 1) if fair else None
    if edge and edge > 0:
        pro.insert(0, f"Price is {edge:g}% above fair")
    rec, agree = ai_record(record)
    last = [x["result"] for x in (record or {}).get("recent") or [] if x.get("result") in ("win", "loss")][:10]
    loc = start.astimezone(MEL)
    return {"lg": lg, "game": f"{ev['away_team']} at {ev['home_team']}", "when": loc.strftime("%a %-I:%M") + loc.strftime("%p").lower(),
            "name": p.get("n") or it["desc"], "bet": f"{side} {pt:g} {label}", "px": f"${px:.2f}", "book": it.get("book") or "",
            "edge": edge, "need": round(100 / px), "chance": round(100 / float(fair)) if fair else None, "stake": it.get("stake"),
            "ai": it.get("ai") or {}, "rows": rows, "cols": [f"Last {n5}", f"All {na}" + (" here" if moved else "")],
            "ctx": ctx, "pro": pro[:4], "con": con[:4], "rec": rec, "agree": agree, "last": last,
            "at": _t(it.get("repriced") or it["at"]).astimezone(MEL).strftime("%-d %b, %-I:%M") + _t(it.get("repriced") or it["at"]).astimezone(MEL).strftime("%p").lower()}


CSS = """@font-face{font-family:A;src:url(FONT/Archivo.ttf);font-weight:100 900}
*{box-sizing:border-box;margin:0;min-width:0}body{width:1080px;background:#040607;color:#fff;font:500 29px/1.32 A;padding:36px 34px;display:grid;gap:20px}
.top{display:flex;justify-content:space-between;align-items:center}.top img{height:92px}.m{color:#a9b6b2}
.b{background:#0b1113;border:3px solid #22302f;border-radius:24px;padding:22px 26px}.g2{display:grid;grid-template-columns:1fr 1fr;gap:20px}
h2{font-size:33px;font-weight:750;margin-bottom:10px;display:flex;justify-content:space-between;align-items:center}
.pill{font-size:26px;font-weight:800;border-radius:14px;padding:4px 18px;background:#3dff62;color:#041207}.pill.pass{background:#ff5b5b;color:#200}.pill.split{background:#ffcc55;color:#221600}
h1{font-size:62px;font-weight:850;line-height:1.05}.bet{font-size:38px;font-weight:600;margin-top:4px}.f{display:flex;gap:44px;margin-top:18px;border-top:3px solid #22302f;padding-top:16px}.f b{display:block;font-size:46px;line-height:1.1}
.gr{color:#3dff62}.v{border-color:#3dff62;display:flex;justify-content:space-between;align-items:center;gap:24px}.v b{font-size:80px;font-weight:900;line-height:1;color:#3dff62}.v.pass{border-color:#ff5b5b}.v.pass b{color:#ff5b5b}.v.split{border-color:#ffcc55}.v.split b{color:#ffcc55}
.cl{display:-webkit-box;-webkit-line-clamp:5;-webkit-box-orient:vertical;overflow:hidden}
table{width:100%;border-collapse:collapse}td,th{padding:8px 0;text-align:right;border-top:2px solid #1c2827;font-weight:600}tr:first-child th{border:0;color:#a9b6b2;font-size:26px}td:first-child{text-align:left}
ul{list-style:none;padding:0}li{padding:5px 0 5px 38px;position:relative}li::before{content:"✓";position:absolute;left:0;color:#3dff62;font-weight:900}.con li::before{content:"!";left:8px;color:#ffcc55}
.kv{display:flex;justify-content:space-between;gap:20px;padding:7px 0;border-top:2px solid #1c2827}.kv:first-of-type{border:0}.kv b{text-align:right}
.sq{display:flex;gap:12px}.sq i{width:64px;height:58px;border-radius:12px;background:#24b34a;display:grid;place-items:center;font-style:normal;font-weight:900;font-size:36px}.sq i.l{background:#e04848}
.s{background:#ffcc55;color:#221600;font-weight:800;text-align:center;border-radius:14px;padding:8px}"""


def page(d, sample=""):
    e = lambda x: html.escape(str(x))
    box = lambda t, body, c="": f'<div class="b {c}"><h2>{t}</h2>{body}</div>'
    a, H = d["ai"], []
    if sample:
        H.append(f'<div class="s">{e(sample)}</div>')
    H.append(f'<div class="top"><img src="{(ROOT / "logo-nav.png").as_uri()}"><div class="m" style="text-align:right">{e(d["lg"])}, {e(d["when"])} Melbourne<br>{e(d["game"])}</div></div>')
    figs = [(d["px"], d["book"] or "price", "")] + ([(f'{d["edge"]:+g}%', "edge", "gr" if d["edge"] > 0 else "")] if d["edge"] is not None else []) \
        + ([(f'{d["stake"]:g}U', "stake", "")] if d.get("stake") else []) + ([(f'{d["chance"]}%', f'fair chance, needs {d["need"]}%', "")] if d["chance"] else [])
    H.append(f'<div class="b"><h1>{e(d["name"])}</h1><div class="bet">{e(d["bet"])}</div><div class="f">'
             + "".join(f'<div><b class="{c}">{e(x)}</b><span class="m">{e(y)}</span></div>' for x, y, c in figs) + "</div></div>")
    who = [(n, a.get(n.lower())) for n in ("Claude", "Gemini")]
    if all(x for _, x in who):
        H.append('<div class="g2">' + "".join(f'<div class="b"><h2>{n}<span class="pill {x[0]}">{x[0].upper()}</span></h2><p class="cl">{e(x[1])}</p>'
                 + ('<p class="m">Changed its call after the debate</p>' if x[2] else "") + "</div>" for n, x in who) + "</div>")
    if a.get("final") in ("back", "pass", "split"):
        t = {"back": "Both AIs say BACK", "pass": "Both AIs say PASS", "split": "The AIs disagree"}[a["final"]]
        H.append(f'<div class="b v {a["final"]}"><div><div style="font-size:33px;font-weight:750">AI debate result</div><div class="m">{t}. A second look, not a sure thing.</div></div><b>{a["final"].upper()}</b></div>')
    H.append(box("Numbers", "<table><tr><th></th>" + "".join(f"<th>{e(c)}</th>" for c in d["cols"] + ["Line"]) + "</tr>"
                 + "".join("<tr>" + "".join(f"<td>{e(c)}</td>" for c in r) + "</tr>" for r in d["rows"]) + "</table>"))
    H.append(box("Matchup and game", "".join(f'<div class="kv"><span class="m">{e(k)}</span><b>{e(x)}</b></div>' for k, x in d["ctx"])))
    ul = lambda xs: "<ul>" + "".join(f"<li>{e(x)}</li>" for x in xs or ["Nothing clear in the numbers"]) + "</ul>"
    H.append('<div class="g2">' + box("For it", ul(d["pro"])) + box("Against it", ul(d["con"]), "con") + "</div>")
    if d["rec"]:
        H.append('<div class="g2">' + box("AI record", "".join(f'<div class="kv"><span>{n}</span><b>{100 * r / t:.1f}% right</b></div><div class="m">{r} of {t} settled bets</div>' for n, r, t in d["rec"]))
                 + (box("AI agreement", f'<div style="font-size:76px;font-weight:900;line-height:1.1">{100 * d["agree"][0] / d["agree"][1]:.0f}%</div><p class="m">Same call in {d["agree"][0]} of {d["agree"][1]} debates. Claude sees Gemini\'s call first.</p>') if d["agree"][1] else "") + "</div>")
    if d["last"]:
        H.append(box("Last 10 settled alerts" if len(d["last"]) == 10 else "Latest settled alerts", '<div class="sq">' + "".join(f'<i class="{"" if r == "win" else "l"}">{"✓" if r == "win" else "✕"}</i>' for r in d["last"]) + '</div><p class="m" style="margin-top:8px">Newest first</p>'))
    H.append(f'<div class="m" style="font-size:24px">Price when alerted, {e(d["at"])}. Check the live price before betting.<br>18+ only. Gamble responsibly. Gambling Help Online 1800 858 858</div>')
    return '<!DOCTYPE html><meta charset="utf-8"><style>' + CSS.replace("FONT", (ROOT / "vendor/fonts").as_uri()) + "</style>" + "".join(H)


def render(d, path, sample=""):
    exe = os.environ.get("CHROME") or shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
    if not exe:
        print("::notice::alert card: no Chrome here, skipping")
        return False
    from PIL import Image
    with tempfile.TemporaryDirectory() as t:
        src, png = Path(t) / "c.html", Path(t) / "c.png"
        src.write_text(page(d, sample))
        subprocess.run([exe, "--headless", "--no-sandbox", "--disable-gpu", "--hide-scrollbars", "--allow-file-access-from-files", f"--user-data-dir={t}/p",
                        "--window-size=1080,3800", "--virtual-time-budget=2000", f"--screenshot={png}", src.as_uri()], capture_output=True, timeout=40)
        if not png.exists():
            return False
        im = Image.open(png).convert("RGB")   # cut the empty space under the card
        bg = Image.new("RGB", im.size, (4, 6, 7))
        from PIL import ImageChops
        im.crop((0, 0, im.width, min(im.height, ImageChops.difference(im, bg).getbbox()[3] + 32))).save(path)
    return True


def upload(cid, mid, png):
    """Add the image to a message the bot already posted (its text and panels stay as they are)."""
    b = uuid.uuid4().hex
    body = (f'--{b}\r\nContent-Disposition: form-data; name="payload_json"\r\nContent-Type: application/json\r\n\r\n'
            + json.dumps({"attachments": [{"id": 0, "filename": "overlay-card.png"}]})
            + f'\r\n--{b}\r\nContent-Disposition: form-data; name="files[0]"; filename="overlay-card.png"\r\nContent-Type: image/png\r\n\r\n').encode() \
        + png + f"\r\n--{b}--\r\n".encode()
    req = urllib.request.Request(f"{discord_post.API}/channels/{cid}/messages/{mid}", method="PATCH", data=body, headers={
        "Authorization": f"Bot {discord_post.TOKEN}", "Content-Type": f"multipart/form-data; boundary={b}", "User-Agent": "DiscordBot (https://overlay.tips, 1.0)"})
    global _waited
    while True:
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                r.read()
            return
        except urllib.error.HTTPError as e:
            if e.code != 429:
                raise
            try:
                wait = float(json.loads(e.read() or b"{}").get("retry_after") or 0)
            except Exception:
                wait = 0
            wait = max(wait, float(e.headers.get("Retry-After") or 1)) + 0.5
            if _waited + wait > MAX_WAIT:
                raise Busy(f"Discord wants a {wait:.0f}s wait")
            _waited += wait
            time.sleep(wait)


def attach(it, data, lineups, record):
    """One card per posted message. Never raises: a card problem can't touch the alert or its prices."""
    global _done
    todo = [m for m in it.get("msgs") or [] if m[1] not in (it.get("carded") or [])]
    if not todo or _done >= MAX_PER_RUN or it.get("card_errs", 0) >= 3 or os.environ.get("ALERT_CARDS") != "1":
        return
    try:
        d = facts(data, it, lineups, record)
        if not d:
            return
        _done += 1
        with tempfile.TemporaryDirectory() as t:
            if not render(d, f"{t}/card.png"):
                raise RuntimeError("no image drawn")
            png = Path(f"{t}/card.png").read_bytes()
        for cid, mid in todo:
            upload(cid, mid, png)
            it.setdefault("carded", []).append(mid)
        print(f"alert card posted: {it.get('sel')} ({len(todo)} message{'s' if len(todo) > 1 else ''})")
    except Busy as e:
        _done = MAX_PER_RUN   # stop for this run, pick up where we left off on the next one
        print(f"alert cards: {e}, carrying on next run")
    except Exception as e:
        it["card_errs"] = it.get("card_errs", 0) + 1
        print(f"::warning::alert card failed for {it.get('sel')}: {type(e).__name__} {e}")
