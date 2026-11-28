"""The NBA's own injury report (the league's public PDF, updated every 15 min on game days).

BALLDONTLIE's injury feed can miss late game-day additions (e.g. Diabaté, illness, 28 Nov 2026: never
showed up in BDL at all). The league report is the source everyone else copies, so we read it too
and merge it over BDL's statuses.

latest(day) -> {name key: {"n": "Moussa Diabaté", "s": "Questionable", "d": "Injury/Illness - Illness"}}
               plus "_url" with the report it came from. {} if nothing could be read (never raises).
"""
import io, re, urllib.error, urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
BASE = "https://ak-static.cms.nba.com/referee/injury/Injury-Report_{d}_{t}.pdf"
UA = {"User-Agent": "Mozilla/5.0 (Overlay Tips injury check)"}
STATUSES = "Out|Doubtful|Questionable|Probable|Available"
_W = r"[A-Za-zÀ-ÖØ-öø-ÿ'’.\-]+"
# "Diabaté, Moussa Questionable Injury/Illness - Illness"   "Brown Jr., Mikel Out ..."
ROW = re.compile(rf"({_W}(?: (?:Jr\.?|Sr\.?|II|III|IV|V))?),\s*({_W}(?: {_W})?)\s+({STATUSES})\b(.*)")


def _fetch(url):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
            return r.read()
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError):
        return None


def _find(now):
    """Newest report for today: walk back in 15-min steps (up to ~6 h)."""
    t = now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0)
    for _ in range(24):
        d = t.strftime("%Y-%m-%d")
        for stamp in ([t.strftime("%I_%M%p")] + ([t.strftime("%I%p")] if t.minute == 0 else [])):
            url = BASE.format(d=d, t=stamp)
            pdf = _fetch(url)
            if pdf and pdf[:4] == b"%PDF":
                return url, pdf
        t -= timedelta(minutes=15)
    return None, None


def _text(pdf):
    try:
        import pdfplumber
        with pdfplumber.open(io.BytesIO(pdf)) as doc:
            return "\n".join(p.extract_text() or "" for p in doc.pages)
    except ImportError:
        from pypdf import PdfReader
        return "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(pdf)).pages)


def latest(day=None, key=lambda n: n.lower()):
    now = datetime.now(ET)
    try:
        url, pdf = _find(now)
        if not pdf:
            print("::warning::NBA official injury report: none found")
            return {}
        out = {"_url": url}
        game_day = (day or now.strftime("%Y-%m-%d"))
        mdy = datetime.strptime(game_day, "%Y-%m-%d").strftime("%m/%d/%Y")
        section = None
        for line in _text(pdf).splitlines():
            m = re.search(r"\b(\d{2}/\d{2}/\d{4})\b", line)
            if m:
                section = m.group(1)   # report lists today's games then upcoming ones
            if section and section != mdy:
                continue
            m = ROW.search(line)
            if not m:
                continue
            last, first, status, reason = m.groups()
            name = f"{first} {last}".strip()
            out[key(name)] = {"n": name, "s": status, "d": reason.strip()[:140]}
        print(f"NBA official injury report: {len(out) - 1} players ({url.rsplit('/', 1)[-1]})")
        return out
    except Exception as e:   # never break the main alerts loop
        print(f"::warning::NBA official injury report failed: {e}")
        return {}


if __name__ == "__main__":
    import json
    print(json.dumps(latest(), indent=1, ensure_ascii=False))
