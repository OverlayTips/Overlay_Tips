"""The Discord text of a player prop alert as one short paragraph (the numbers panel and image card have the detail).

para(p, lines) -> [one paragraph], or None to keep the old layout. lines = the alert's own lines in value_alerts.py, so
the wording and numbers are the same ones; repeats (the price section, the AI score line) are dropped. Discord only:
phone pushes, the write-up the founder rules read and the bet log all stay as they were.
"""
import re

_EMOJI = re.compile(r"^[^\w$]+")
SKIP = ("Price:",)   # the price is already in the first sentence


def _end(s):
    s = s.strip()
    return s if not s or s[-1] in ".!?" else s + "."


def _ai(da):
    """Both calls in one or two sentences, in the order they happened."""
    g, db = da.get("ai") or {}, da.get("debate") or {}
    if not g.get("verdict"):
        return ""
    why = lambda x: f": {x['why'].strip()}" if x.get("why") else ""
    c, rp = db.get("claude") or {}, db.get("reply") or {}
    s = _end(f"Gemini said {g['verdict'].upper()}{why(g)}")
    if c.get("verdict"):
        s += " " + _end(f"Claude said {c['verdict'].upper()}{why(c)}")
        if rp.get("verdict") and rp["verdict"] != g["verdict"]:
            s += f" Gemini then changed to {rp['verdict'].upper()}."
    return s


def para(p, lines):
    if not (p.get("log") or {}).get("desc") or len(lines) < 2:
        return None
    game = _EMOJI.sub("", lines[0]).replace(" · ", ", ")
    bits = lines[1].split("\n")
    price, extra = bits[0].replace(" · ", ", "), []
    price = price.replace("½ stake", "half stake")
    for b in bits[1:]:   # sharp move, late news, repeat notes; the AI lines are rebuilt below
        if not b.startswith(("🤖", "🧠", "⚖️")):
            extra.append(_end(b.strip()))
    ai, secs, verdict = _ai(p.get("da") or {}), [], ""
    for w in lines[2:]:
        for s in w.split("\n\n"):
            t = _EMOJI.sub("", s).strip()
            if not t or t.startswith(SKIP):
                continue
            t = re.sub(r"^(Form|Matchup|Role|Game|Model): ", "", t)
            if t.startswith("Verdict: "):
                verdict = _end(t[9:])
            else:
                secs.append(_end(t.replace("\n", " ")))
    return [" ".join(x for x in [_end(game), _end(price)] + extra + secs + [ai, verdict] if x)]
