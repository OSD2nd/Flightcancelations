"""One-off: fill the weather model test page with past flights (since tracking started).

Open-Meteo keeps each model's older forecasts ("previous runs"): for any hour, what the model said
1, 2, 3 ... days before. For every flight in data/predictions/ we rebuild each model's line from those
and score it with the same formula the live comparison uses:
  5 days out ... 1 day out -> point stamped that many days before the flight
  latest run               -> point stamped 3 h before the flight (stands in for "morning of")
The airport report/EC wording line can't be rebuilt (it isn't archived), so past flights have model
lines only. Live points already recorded are kept; backfilled points only go before them.

Run on GitHub (the sandbox can't reach the archive): python -m ksalerts.modelbackfill
"""
import glob, json, os, urllib.error, urllib.parse, urllib.request
from datetime import date, datetime, timedelta

from . import clock, features as F, modelcompare as MC, weather

URL = "https://previous-runs-api.open-meteo.com/v1/forecast"
DAYS = [0, 1, 2, 3, 4, 5]


def _one(lat, lon, start, end, model, fields):
    q = dict(latitude=lat, longitude=lon, timezone="GMT", hourly=",".join(fields), models=model,
             start_date=start.isoformat(), end_date=end.isoformat())
    import time
    for attempt in range(4):
        time.sleep(1.5)                                   # be gentle with the free archive
        try:
            with urllib.request.urlopen(URL + "?" + urllib.parse.urlencode(q), timeout=60) as r:
                return json.load(r)["hourly"]
        except urllib.error.HTTPError as e:
            if e.code == 400:
                return None
            if e.code != 429 and e.code < 500:
                raise
        except (urllib.error.URLError, TimeoutError, OSError):
            pass
        time.sleep(30 * (attempt + 1))
    raise RuntimeError("archive not answering")


def fetch(lat, lon, start, end, model):
    """{day offset: {naive local hour: row}} for one model. One request per weather field, so a field
    the archive doesn't keep is skipped instead of failing the lot."""
    names = (weather.HOURLY + "," + weather.LEVELS).split(",")
    h, missing = {}, []
    for n in names:
        got = _one(lat, lon, start, end, model, [n if d == 0 else f"{n}_previous_day{d}" for d in DAYS])
        if got is None:                                   # try today's run alone
            got = _one(lat, lon, start, end, model, [n])
            missing.append(n if got is None else n + " (older runs)")
        if got:
            h.update(got)
    if missing:
        print(f"  {model}: archive lacks {', '.join(missing)}")
    if "time" not in h:
        return {}
    out = {}
    for d in DAYS:
        rows = {}
        for i, t in enumerate(h["time"]):
            row = {}
            for n in names:
                v = (h.get(n if d == 0 else f"{n}_previous_day{d}") or [None] * (i + 1))[i]
                if v is not None:
                    row[n] = v
            if row:
                rows[datetime.fromisoformat(t) + timedelta(hours=clock.OFFSET)] = row
        if rows:
            out[d] = rows
    return out


def main():
    cfg = json.load(open("config.json"))
    clock.setup(cfg)
    flights = {}
    for p in sorted(glob.glob("data/predictions/*.json")):
        flights.update(json.load(open(p)))
    today = clock.now().date().isoformat()
    flights = {k: v for k, v in flights.items() if k[:10] < today and v.get("sched")}
    if not flights:
        print("no past flights")
        return
    start = date.fromisoformat(min(k[:10] for k in flights)) - timedelta(days=1)
    end = date.fromisoformat(max(k[:10] for k in flights)) + timedelta(days=1)

    data = {}          # place -> src -> day offset -> rows
    for code, ap in list(cfg["airports"].items()) + [("HUB", cfg["hub"])]:
        for src, model in MC.MODELS.items():
            try:
                data.setdefault(code, {})[src] = fetch(ap["lat"], ap["lon"], start, end, model)
                print(f"{code} {src}: day offsets {sorted(data[code][src])}")
            except Exception as e:
                print(f"[warn] {code} {src}: {e}")

    files, added = {}, 0
    for key, v in flights.items():
        d, code, _ = key.split("|")
        if code not in cfg["airports"]:
            continue
        here = datetime.fromisoformat(f"{d}T{v['sched']}")
        there = here - timedelta(minutes=75) if v.get("direction") == "arr" else here + timedelta(minutes=75)
        ap = cfg["airports"][code]
        lim, bor = ap.get("ceiling_limit_ft"), bool(ap.get("wx_fallback"))
        path = f"{MC.DIR}/{d[:7]}.json"
        recs = files.setdefault(path, MC._load(path))
        rec = recs.get(key) or {"sched": v["sched"], "direction": v.get("direction"), "p": {}}
        for src in MC.MODELS:
            pts = []
            for off in sorted(DAYS, reverse=True):
                o = weather.window(data.get(code, {}).get(src, {}).get(off, {}), here, 1, 1)
                hb = weather.window(data.get("HUB", {}).get(src, {}).get(off, {}), there, 1, 1)
                if not o:
                    continue
                stamp = here - (timedelta(hours=3) if off == 0 else timedelta(days=off))
                pct = round(100 * F.probability(F.extract(o, hb, None, None, None, lim, bor)))
                pts.append([stamp.strftime("%Y-%m-%dT%H:%M"), pct])
            live = rec["p"].get(src, [])
            first = live[0][0] if live else "9999"
            keep = [p for p in pts if p[0] < first]
            if keep:
                rec["p"][src] = keep + live
                rec["backfilled"] = True
                recs[key] = rec
                added += 1
    os.makedirs(MC.DIR, exist_ok=True)
    for path, recs in files.items():
        with open(path, "w") as f:
            json.dump(recs, f, separators=(",", ":"))
    print(f"backfilled {added} model lines over {len(flights)} past flights")


if __name__ == "__main__":
    main()
