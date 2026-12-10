"""Weather-model comparison (test page docs/models.html).

Every flight is scored separately with each weather system, using the same rules, so their forecast
lines can be compared against what actually happened:

  gem    Environment Canada GEM (seamless: HRDPS -> RDPS -> GDPS) - what the main forecast uses
  hrdps  Environment Canada HRDPS only (2.5 km, ~2 days ahead)
  ecmwf  European ECMWF IFS
  gfs    US NOAA GFS
  icon   German DWD ICON
  official  the airport's own report + forecast (METAR/TAF) and Environment Canada's wording - no model

Model lines use model weather only (no airport report, no wording), so they measure the model itself.
Saved to data/model_compare/YYYY-MM.json: {"date|airport|flight": {"sched", "direction",
"p": {source: [[stamp, pct], ...]}}}, a point every 3 h or when a line moves 5+ points.
"""
import glob, json, os, urllib.parse
from datetime import datetime, timedelta

from . import features as F, weather

DIR = "data/model_compare"
PUBLIC = "docs/model_compare.json"
MODELS = {"gem": "gem_seamless", "hrdps": "gem_hrdps_continental", "ecmwf": "ecmwf_ifs025",
          "gfs": "gfs_seamless", "icon": "icon_seamless"}
NAMES = {"gem": "Environment Canada (GEM)", "hrdps": "Environment Canada high-res (HRDPS)",
         "ecmwf": "European (ECMWF)", "gfs": "US (GFS)", "icon": "German (ICON)",
         "official": "Airport report/forecast + EC wording"}


def fetch(lat, lon, start, end):
    """{source: {naive local hour: row}} for all models in ONE request."""
    from . import clock
    names = (weather.HOURLY + "," + weather.LEVELS).split(",")
    q = dict(latitude=lat, longitude=lon, timezone="GMT", hourly=",".join(names),
             models=",".join(MODELS.values()), start_date=start.isoformat(),
             end_date=(end + timedelta(days=1)).isoformat())
    h = weather._get("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(q))["hourly"]
    out = {}
    for src, model in MODELS.items():
        rows = {}
        for i, t in enumerate(h["time"]):
            row = {k: (h.get(f"{k}_{model}") or [None] * (i + 1))[i] for k in names}
            row = {k: v for k, v in row.items() if v is not None}
            if row:
                rows[datetime.fromisoformat(t) + timedelta(hours=clock.OFFSET)] = row
        if rows:
            out[src] = rows
    return out


def _pack(d):
    return {src: {k.isoformat(): v for k, v in rows.items()} for src, rows in d.items()}


def _unpack(d):
    return {src: {datetime.fromisoformat(k): v for k, v in rows.items()} for src, rows in d.items()}


def get_models(cfg, days, quiet=False):
    """{place code: {source: {hour: row}}}, cached 2 h (kept 3 days if a fetch fails)."""
    import time
    os.makedirs(weather.CACHE_DIR, exist_ok=True)
    out = {}
    for code, ap in list(cfg["airports"].items()) + [("HUB", cfg["hub"])]:
        path = f"{weather.CACHE_DIR}/cmp_{code}.json"
        saved = None
        try:
            with open(path) as f:
                saved = json.load(f)
        except Exception:
            pass
        age = (time.time() - saved["at"]) / 3600 if saved else None
        if saved and (quiet or age < 2):
            out[code] = _unpack(saved["data"])
            continue
        try:
            data = fetch(ap["lat"], ap["lon"], days[0], days[-1])
            with open(path, "w") as f:
                json.dump({"at": time.time(), "data": _pack(data)}, f)
            out[code] = data
        except Exception as e:
            print(f"[warn] model comparison fetch failed for {code}: {e}")
            if saved and age < 72:
                out[code] = _unpack(saved["data"])
    return out


def score(results, models, avs, cfg, now):
    """{key: {source: pct}} for every flight. avs = {key: (origin airport conditions, ec signals)}."""
    out = {}
    for r in results:
        key = f"{r['date']}|{r['airport']}|{r['flight']}"
        here = datetime.fromisoformat(f"{r['date']}T{r['dep_local']}")
        block = timedelta(minutes=75)
        there = here - block if r["direction"] == "arr" else here + block
        ap = cfg["airports"][r["airport"]]
        lim, bor = ap.get("ceiling_limit_ft"), bool(ap.get("wx_fallback"))
        line = {}
        for src in MODELS:
            o = weather.window((models.get(r["airport"]) or {}).get(src, {}), here, 1, 1)
            hb = weather.window((models.get("HUB") or {}).get(src, {}), there, 1, 1)
            if o:
                line[src] = round(100 * F.probability(F.extract(o, hb, None, None, None, lim, bor)))
        av, ec = avs.get(key, (None, None))
        if av or ec:
            line["official"] = round(100 * F.probability(F.extract(None, None, av, None, ec, lim, bor)))
        if line:
            out[key] = line
    return out


def _load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def record(results, lines, now):
    """Save a point per source every 3 h, or sooner when that line moves 5+ points (until the flight)."""
    stamp = now.strftime("%Y-%m-%dT%H:%M")
    files = {}
    for r in results:
        key = f"{r['date']}|{r['airport']}|{r['flight']}"
        if key not in lines or now > datetime.fromisoformat(f"{r['date']}T{r['dep_local']}") + timedelta(minutes=30):
            continue
        path = f"{DIR}/{r['date'][:7]}.json"
        recs = files.setdefault(path, _load(path))
        rec = recs.setdefault(key, {"sched": r["dep_local"], "direction": r["direction"], "p": {}})
        for src, pct in lines[key].items():
            pts = rec["p"].setdefault(src, [])
            last = pts[-1] if pts else None
            if (last is None or abs(pct - last[1]) >= 5
                    or now - datetime.fromisoformat(last[0]) >= timedelta(hours=3)):
                pts.append([stamp, pct])
    os.makedirs(DIR, exist_ok=True)
    for path, recs in files.items():
        with open(path, "w") as f:
            json.dump(recs, f, separators=(",", ":"))


def publish(today, outcomes, days_back=45):
    """docs/model_compare.json: the lines + each flight's outcome (from the main track record)."""
    cutoff = (today - timedelta(days=days_back)).isoformat()
    out = {}
    for path in sorted(glob.glob(f"{DIR}/*.json")):
        for k, v in _load(path).items():
            if k[:10] >= cutoff:
                out[k] = {**v, "outcome": (outcomes.get(k) or {}).get("outcome")}
    with open(PUBLIC, "w") as f:
        json.dump({"names": NAMES, "flights": out}, f, separators=(",", ":"))
