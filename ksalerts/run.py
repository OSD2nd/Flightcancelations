"""Score the coming week's flights, write the dashboard data, send email alerts.

The GitHub workflow runs this every 30 minutes with --scheduled: the dashboard
data is refreshed every time, but emails only go out at the times in
config.json "alert_times" (local time).

Email recipients come from the private ALERT_EMAILS secret (comma separated),
falling back to the sending address SMTP_USER. They are never written to the repo.
"""
import argparse, json, os, re
from datetime import date, datetime, timedelta, timezone

from . import alert, aviation, clock, eccc, events, tracking, features as F, flights, history, weather, webcam

OUT = "docs/latest.json"
STATE = "data/state.json"
LATE_OK_HOURS = 3  # a scheduled check still runs if GitHub starts it up to this late


def demo_weather(code, days):
    """Fake weather for offline testing: valley fog + snow at Castlegar tomorrow."""
    out = {}
    for d in days:
        for h in range(24):
            t = datetime(d.year, d.month, d.day, h)
            r = dict(temperature_2m=1.0, precipitation=0.0, snowfall=0.0, weather_code=3,
                     visibility=20000, cloud_cover_low=40, wind_speed_10m=10, wind_gusts_10m=20)
            if code == "YCG" and d == days[1] and 10 <= h <= 14:
                r.update(weather_code=45, visibility=700, cloud_cover_low=100, snowfall=0.4)
            if code == "YZZ" and d == days[1] and 8 <= h <= 12:
                r.update(visibility=3500, cloud_cover_low=95, wind_gusts_10m=38)
            out[t] = r
    return out


def load_state():
    try:
        with open(STATE) as f:
            s = json.load(f)
    except Exception:
        s = {}
    if "alerts" not in s:  # older flat format
        s = {"alerts": {}, "runs": []}
    s.setdefault("runs", [])
    s.setdefault("status_runs", [])
    return s


def in_quiet_hours(now, cfg):
    """Night hours (config "quiet_hours", default 21:00-05:00) when we don't fetch new weather:
    nothing flies, and the forecasts are fetched again before the morning flights."""
    start, end = cfg.get("quiet_hours", ["21:00", "05:00"])
    t = now.strftime("%H:%M")
    return (t >= start or t < end) if start > end else (start <= t < end)


def smooth_risk(results, state, now, cfg):
    """Calm the number down: each run moves the risk only part of the way toward the new
    forecast, so one odd run (a source timing out, a model wobble) can't swing it from 8% to 86%.
    More than 2 days out it moves half-way in ~17 h, 12-48 h out in ~8 h, 3-12 h out in ~2 h, and in
    the last 3 h in ~30 min.
    A cancellation or diversion from the airline always shows straight away."""
    import math
    sm = state.setdefault("smooth", {})
    for r in results:
        if r.get("no_forecast") or history.is_cancelled(r["status"]) or "divert" in str(r["status"]).lower():
            continue
        key = f"{r['date']}|{r['airport']}|{r['flight']}"
        raw = r["forecast_risk"]
        hrs = (datetime.fromisoformat(f"{r['date']}T{r['dep_local']}") - now).total_seconds() / 3600
        # slower far out, where model runs wobble from day to day; quick in the last few hours, where
        # the airport's own report is real news. Tested on Nov 12 - Dec 14: halves the up-and-down
        # movement (322 -> 167 points per flight) with no loss of accuracy.
        tau = 24.0 if hrs > 48 else 12.0 if hrs > 12 else 3.0 if hrs > 3 else 0.75
        prev = sm.get(key)
        v = raw
        if prev:
            dt = max(0.0, (now - datetime.fromisoformat(prev["at"])).total_seconds() / 3600)
            v = prev["v"] + (1 - math.exp(-dt / tau)) * (raw - prev["v"])
        sm[key] = {"v": round(v, 3), "at": now.isoformat(timespec="minutes")}
        r["raw_risk"] = raw
        r["forecast_risk"] = r["risk"] = r["own_risk"] = round(v, 3)
        r["level"] = F.level(v, cfg["watch_threshold"], cfg["alert_threshold"])


def remember_longer_range(results, now, cfg, share=0.5, near_h=3, mid_h=36, far_h=96):
    """From 36 h out until 3 h before the flight, show half the current forecast and half the average
    of the forecasts made 36-96 h before it. Environment Canada's high-resolution model takes over about
    2 days out and repeatedly dropped flights that the longer-range runs had right (19 of 29 night-before
    misses, Nov 25 - Dec 10); its night-before Brier score improves 0.261 -> 0.238 with this. In the last
    3 h the airport report rules alone. An airline cancellation always shows straight away."""
    recs = {}
    for r in results:
        if r.get("no_forecast") or history.is_cancelled(r["status"]) or "divert" in str(r["status"]).lower():
            continue
        t0 = datetime.fromisoformat(f"{r['date']}T{r['dep_local']}")
        ahead = (t0 - now).total_seconds() / 3600
        if not (near_h < ahead <= mid_h):
            continue
        path = f"{tracking.DIR}/{r['date'][:7]}.json"
        if path not in recs:
            recs[path] = tracking._load(path)
        rec = recs[path].get(f"{r['date']}|{r['airport']}|{r['flight']}") or {}
        mem = [p[1] / 100 for p in rec.get("p", [])
               if mid_h <= (t0 - datetime.fromisoformat(p[0])).total_seconds() / 3600 <= far_h]
        if not mem:
            continue
        m = sum(mem) / len(mem)
        v = round((1 - share) * r["forecast_risk"] + share * m, 3)
        r["memory_risk"] = round(m, 3)
        r["forecast_risk"] = r["risk"] = r["own_risk"] = v
        r["level"] = F.level(v, cfg["watch_threshold"], cfg["alert_threshold"])


def one_per_day(results, now, cfg, near_h=3):
    """One number per airport per day: flights at the same airport on the same day almost always
    share a fate (62 of 65 airport-days, Nov 12 - Dec 14), so each shows the day's average instead of
    wobbling on its own. In the last 3 h before a flight its own number (the airport report) rules.
    Airline cancellations and diversions show straight away and don't count toward the average."""
    days = {}
    for r in results:
        if r.get("no_forecast") or history.is_cancelled(r["status"]) or "divert" in str(r["status"]).lower():
            continue
        days.setdefault((r["airport"], r["date"]), []).append(r)
    for rs in days.values():
        if len(rs) < 2:
            continue
        v = round(sum(r["forecast_risk"] for r in rs) / len(rs), 3)
        for r in rs:
            t0 = datetime.fromisoformat(f"{r['date']}T{r['dep_local']}")
            if (t0 - now).total_seconds() / 3600 <= near_h:
                continue
            r["own_flight_risk"] = r["forecast_risk"]
            r["day_risk"] = v
            r["forecast_risk"] = r["risk"] = r["own_risk"] = v
            r["level"] = F.level(v, cfg["watch_threshold"], cfg["alert_threshold"])


def local_shift(cfg, today, now, window=30, shrink=20, lead_h=24):
    """How far each airport's everyday risk should move, learned from its own last 30 days.
    The starting weights assume cancellations are rare (4% with no warning signs), but Trail cancelled
    over half its flights Nov 12 - Dec 15, many on days with no sign in the forecast (Dec 16 freezing
    fog: 4% all week). We find the shift that makes the night-before forecasts match how often that
    airport actually cancelled, then trust it only partly (n / (n + 20) flights), so a few days can't
    swing it. Tested day by day using only earlier days: night-before error 0.294 -> 0.237, right
    58% -> 69%; 3 days out 0.250 -> 0.193. After a calm spell it drifts back down by itself.
    Cancellations for reasons other than weather don't count."""
    import math
    try:
        recs = tracking.collect(today, days_back=window + 2, now=now)
    except Exception as e:
        print(f"[warn] local everyday risk: {e}")
        return {}
    lo = (today - timedelta(days=window)).isoformat()
    lg = lambda p: math.log(max(.005, min(.995, p)) / (1 - max(.005, min(.995, p))))
    sg = lambda z: 1 / (1 + math.exp(-z))
    by_ap = {}
    for k, v in recs.items():
        d, code, _ = k.split("|")
        o = str(v.get("outcome") or "")
        if not o or not (lo <= d < today.isoformat()) or re.search(r"uncertain|not weather", o, re.I):
            continue
        t0 = datetime.fromisoformat(f"{d}T{v['sched']}")
        pts = [p for p in v.get("p", []) if (t0 - datetime.fromisoformat(p[0])).total_seconds() / 3600 >= lead_h]
        if pts:
            q = pts[-1]
            raw = sg(lg(q[1] / 100) - (q[4] if len(q) > 4 and q[4] else 0.0))   # without the shift it had then
            by_ap.setdefault(code, []).append((raw, 1 if re.match(r"cancel|divert", o, re.I) else 0))
    out = {}
    for code, xs in by_ap.items():
        rate = sum(o for _, o in xs) / len(xs)
        a, b = -6.0, 6.0
        for _ in range(40):
            m = (a + b) / 2
            if sum(sg(lg(p) + m) for p, _ in xs) / len(xs) < rate:
                a = m
            else:
                b = m
        out[code] = round(m * len(xs) / (len(xs) + shrink), 3)
        print(f"local everyday risk {code}: {len(xs)} flights, {round(100 * rate)}% cancelled -> shift {out[code]:+.2f}")
    return out


def due_slot(now, times, done):
    """The alert time that is due now and not yet handled, as 'YYYY-MM-DD HH:MM', else None."""
    for t in times:
        h, m = map(int, t.split(":"))
        for back in (0, 1):  # a 23:30 slot may run just after midnight
            d = now.date() - timedelta(days=back)
            slot = datetime(d.year, d.month, d.day, h, m)
            key = f"{d.isoformat()} {t}"
            if slot <= now < slot + timedelta(hours=LATE_OK_HOURS) and key not in done:
                return key
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="fake weather, no network")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--scheduled", action="store_true",
                    help="refresh data; only email if one of config alert_times is due")
    ap.add_argument("--now", help="pretend local time, e.g. 2026-11-10T19:07 (testing)")
    ap.add_argument("--train", action="store_true", help="retrain from data/history.csv first")
    ap.add_argument("--backfill", type=int, metavar="DAYS", help="pull past DAYS of flights into history")
    a = ap.parse_args()

    with open("config.json") as f:
        cfg = json.load(f)
    tz = None
    clock.setup(cfg)
    weather.MODEL = cfg.get("weather_model")
    now = (datetime.fromisoformat(a.now) if a.now
           else clock.now())
    quiet = in_quiet_hours(now, cfg)
    weather.HOLD = quiet and not a.demo
    if quiet:
        print("quiet hours: using the saved weather forecasts, not fetching new ones")
    today = now.date()
    state = load_state()

    slot = None
    if a.scheduled:
        slot = due_slot(now, cfg.get("alert_times", ["19:00", "06:30"]), state["runs"])
    may_email = slot is not None or not a.scheduled

    # live flight status: only at config "status_checks" (free API plan is ~400 units/month)
    yesterday_status = None
    sslot = None
    key = os.environ.get("AERODATABOX_KEY") or os.environ.get("AERODATABOX_DIRECT_KEY")
    if key and not a.demo:
        checks = cfg.get("status_checks") or [{"time": t} for t in cfg.get("status_times", ["06:30", "10:00", "16:45"])]
        sslot = due_slot(now, [c["time"] for c in checks], state["status_runs"])
        if sslot:
            chk = next(c for c in checks if c["time"] == sslot.split()[1])
            flights.fetch_status(cfg, today, key, now, chk.get("airports"))
            if chk.get("yesterday"):
                yesterday_status = flights.fetch_yesterday(cfg, today - timedelta(days=1), key, chk["yesterday"])
            state["status_runs"].append(sslot)
            print(f"checked live flight status ({sslot}: {', '.join(chk.get('airports') or cfg['airports'])})")
    live = {} if a.demo else flights.load_status()

    if a.backfill:
        history.backfill(cfg, a.backfill)
    if a.train or a.backfill:
        history.train(cfg)

    model = history.load_model()
    weights = model["weights"] if model else None
    shift = {} if a.demo else local_shift(cfg, today, now)
    n_days = max(1, min(14, int(cfg.get("days_ahead", 7))))
    days = [today + timedelta(days=i) for i in range(n_days)]

    wx, notes = {}, []
    for code, ap_cfg in list(cfg["airports"].items()) + [("HUB", cfg["hub"])]:
        if a.demo:
            wx[code] = demo_weather(code, days)
            continue
        backup = []
        def fetch_model(ap_cfg=ap_cfg, code=code):
            # Environment Canada's GEM scores the flights; Open-Meteo's blend (mostly European) rides along
            # in the same request and is only recorded. MET Norway backup dropped (Dec 10, 2026).
            return weather.fetch_hourly(ap_cfg["lat"], ap_cfg["lon"], days[0], days[-1], False, tz)
        try:
            # fresh every 2 h; if GEM can't be fetched, keep using the last good forecast for up to 7 days
            wx[code], note = weather.cached(f"gem2_{code}", fetch_model, fresh_hours=2, keep_hours=168)
            if note:
                notes.append(f"{ap_cfg['name']}: {note}.")
        except Exception as e:
            print(f"[warn] weather model forecast failed for {code}: {e}")
            wx[code] = {}
            notes.append(f"Weather-model forecast unavailable for {ap_cfg['name']} this run ({e}). "
                         "Days without it show — instead of a risk.")

    # an airport whose forecast didn't load borrows a nearby one's (Trail <- Castlegar, ~25 km)
    for code, ap_cfg in cfg["airports"].items():
        near = ap_cfg.get("wx_fallback")
        if not wx.get(code) and near and wx.get(near):
            wx[code] = {t: dict(r) for t, r in wx[near].items()}
            notes[:] = [n for n in notes if not n.startswith(f"Weather-model forecast unavailable for {ap_cfg['name']}")]
            notes.append(f"{ap_cfg['name']}: its forecast didn't load, so this run uses "
                         f"{cfg['airports'][near]['name']}'s (about 25 km away).")

    # wildfire smoke forecast (fine particles), merged into the same hourly rows
    if not a.demo:
        for code, ap_cfg in list(cfg["airports"].items()) + [("HUB", cfg["hub"])]:
            try:
                smoke, _ = weather.cached(
                    f"smoke_{code}", lambda ap_cfg=ap_cfg: weather.fetch_smoke(ap_cfg["lat"], ap_cfg["lon"], days[0], days[-1]),
                    fresh_hours=3)
                for t, v in smoke.items():
                    if t in wx[code]:
                        wx[code][t]["pm2_5"] = v
                        if wx[code][t].get("alt") is not None:
                            wx[code][t]["alt"]["pm2_5"] = v
            except Exception as e:
                print(f"[warn] smoke forecast failed for {code}: {e}")

    # Environment Canada's official public forecast for each place (hourly words, periods, warnings)
    official = {}
    if not a.demo:
        for code, ap_cfg in list(cfg["airports"].items()) + [("HUB", cfg["hub"])]:
            if ap_cfg.get("eccc_city"):
                # keep the last good copy (up to 12 h): one timeout used to swing a flight from 86% to 8%
                saved = os.path.join(weather.CACHE_DIR, f"eccc_{code}.json")
                for attempt in ((1, 2) if not (quiet and os.path.exists(saved)) else ()):
                    try:
                        official[code] = eccc.fetch(ap_cfg["eccc_city"])
                        os.makedirs(weather.CACHE_DIR, exist_ok=True)
                        with open(saved, "w") as fh:
                            json.dump({"at": now.isoformat(), "fc": official[code]}, fh)
                        break
                    except Exception as e:
                        print(f"[warn] Environment Canada forecast failed for {code} (try {attempt}): {e}")
                if code not in official:
                    try:
                        with open(saved) as fh:
                            old = json.load(fh)
                        if quiet or now - datetime.fromisoformat(old["at"]) <= timedelta(hours=12):
                            official[code] = old["fc"]
                            print(f"[info] using the saved Environment Canada forecast for {code} from {old['at']}")
                    except Exception:
                        pass

    # official airport reports + forecasts (Trail has none, so it borrows Castlegar's)
    stations = sorted({c.get("wx_station") for c in list(cfg["airports"].values()) + [cfg["hub"]]} - {None})
    mets, tafs = {}, {}
    if stations and not a.demo:
        try:
            mets = aviation.metars(stations, hours=24)
        except Exception as e:
            print(f"[warn] airport reports failed: {e}; trying the backup archive")
            try:
                mets = aviation.metars_backup(stations)
                names = {c.get("wx_station"): c["name"] for c in list(cfg["airports"].values()) + [cfg["hub"]]}
                for st, reports in mets.items():
                    for m in reports:
                        m["name"] = names.get(st, st)
                notes.append(f"Airport reports came from the backup archive ({e}).")
            except Exception as e2:
                print(f"[warn] backup airport reports failed: {e2}")
                notes.append(f"Official airport reports unavailable this run ({e}).")
        try:
            tafs = aviation.tafs(stations)
        except Exception as e:
            print(f"[warn] airport forecasts failed: {e}")
            notes.append(f"Pilots' forecast (TAF) unavailable this run ({e}).")
    to_utc = clock.to_utc
    hub_st = cfg["hub"].get("wx_station")

    cmp_inputs = {}   # airport report/forecast + EC wording per flight, for the model comparison page

    def score(f, code, ap_cfg, d, arriving, source):
        """Risk for one flight. `here` = time at the Kootenay airport, `there` = time at Vancouver."""
        block = timedelta(minutes=f.get("block_min", 75))
        here = f["dep"]
        there = here - block if arriving else here + block
        st = ap_cfg.get("wx_station")
        o_av = aviation.conditions(mets.get(st), tafs.get(st), to_utc(here)) if st else None
        h_av = aviation.conditions(mets.get(hub_st), tafs.get(hub_st), to_utc(there)) if hub_st else None
        ec = eccc.signals(official.get(code), here, to_utc, today)
        cmp_inputs[f"{d.isoformat()}|{code}|{f['flight']}"] = (o_av, ec)
        o_rows, h_rows = weather.window(wx[code], here, 1, 1), weather.window(wx["HUB"], there, 1, 1)
        feats = F.extract(o_rows, h_rows, o_av, h_av, ec, ap_cfg.get("ceiling_limit_ft"), bool(ap_cfg.get("wx_fallback")))
        ahead = (here - now).total_seconds() / 3600
        base = weights or F.PRIOR
        w_ap = {**base, "bias": base["bias"] + shift.get(code, 0.0)}   # this airport's own everyday rate
        p = F.lead_shrink(F.probability(feats, w_ap), ahead, w_ap)
        why = F.reasons(feats, weights)
        # the second model (Open-Meteo's blend, mostly the European ECMWF) is scored in the background
        # only: saved with each forecast point so we can compare it with Environment Canada's GEM over
        # the winter. It does not change the number shown (Dec 10, 2026).
        models, shadow = None, None
        alt_o = [r["alt"] for r in o_rows if r.get("alt")]
        if alt_o:
            alt_h = [r["alt"] for r in h_rows if r.get("alt")] or h_rows
            feats_b = F.extract(alt_o, alt_h, o_av, h_av, ec, ap_cfg.get("ceiling_limit_ft"), bool(ap_cfg.get("wx_fallback")))
            shadow = round(F.lead_shrink(F.probability(feats_b, weights), ahead, weights), 3)
            models = {"Environment Canada model": round(p, 3), "European blend (not used)": shadow}
        forecast_p, forecast_why = p, why
        # no weather-model hours and no airport report/forecast: the number would just be the base rate
        no_fc = not weather.window(wx[code], here, 1, 1) and o_av is None and ec is None
        if f.get("dropped"):
            p, why = 1.0, ["Dropped from the airline's flight list since the last check: probably cancelled"]
        elif history.is_cancelled(f["status"]):
            p, why = 1.0, ["Airline already shows this flight as cancelled" +
                           (" (not certain)" if "uncertain" in str(f["status"]).lower() else "")]
        elif "divert" in str(f["status"]).lower():
            p, why = 1.0, ["Airline shows this flight as diverted" +
                           (f" to {f['diverted_to']}" if f.get("diverted_to") else "")]
        hub = cfg["hub"]["code"]
        return {
            "airport": code, "airport_name": ap_cfg["name"], "airline": f["airline"],
            "flight": f["flight"], "date": d.isoformat(), "direction": "arr" if arriving else "dep",
            "from": hub if arriving else code, "to": code if arriving else hub,
            "dep_local": here.strftime("%H:%M"),  # time at the Kootenay airport (arrival time for arrivals)
            "expected_local": f["expected"].strftime("%H:%M") if f.get("expected") and f["expected"] != here else None,
            "status": f["status"], "diverted_to": f.get("diverted_to"),
            # the Vancouver end (from the airline feed): when an arriving plane leaves Vancouver
            "hub_sched": f.get("hub_sched"), "hub_expected": f.get("hub_expected"),
            "risk": round(p, 3), "own_risk": round(p, 3),
            "level": F.level(p, cfg["watch_threshold"], cfg["alert_threshold"]),
            "reasons": why, "schedule_source": source,
            "airport_wx": (o_av["source"] + (f" ({st})" if st != code and st else "")) if o_av else None,
            "ceiling_ft": o_av["ceiling_ft"] if o_av else None,
            "forecast_risk": round(forecast_p, 3), "forecast_reasons": forecast_why, "models": models,
            "no_forecast": no_fc and not history.is_cancelled(f["status"]) and "divert" not in str(f["status"]).lower(),
            "shadow_risk": shadow,
            "base_shift": shift.get(code, 0.0),
            "flags": [k for k, v in feats.items() if v >= 0.4],
            "feat": {k: v for k, v in feats.items() if v},
            "signals": F.signals(feats, weights)}

    def link_aircraft(rs):
        """The plane that flies in from Vancouver is the one that flies back out.
        A departure is at least as risky as the arrival it depends on."""
        for dep in [r for r in rs if r["direction"] == "dep"]:
            t = datetime.fromisoformat(f"{dep['date']}T{dep['dep_local']}")
            ins = [r for r in rs if r["direction"] == "arr" and r["airport"] == dep["airport"]
                   and r["date"] == dep["date"] and r["airline"] == dep["airline"]
                   and timedelta(0) <= t - datetime.fromisoformat(f"{r['date']}T{r['dep_local']}") <= timedelta(hours=2)]
            if not ins:
                continue
            inb = max(ins, key=lambda r: r["dep_local"])
            dep["inbound"] = inb["flight"]
            dep["forecast_risk"] = max(dep["forecast_risk"], inb["forecast_risk"])
            if inb["risk"] > dep["risk"]:
                dep["risk"] = inb["risk"]
                dep["level"] = F.level(dep["risk"], cfg["watch_threshold"], cfg["alert_threshold"])
                lead = ("Incoming plane " + inb["flight"] + " is already cancelled"
                        if history.is_cancelled(inb["status"]) else
                        f"Incoming plane {inb['flight']} is at {round(inb['risk']*100)}% risk")
                extra = [x for x in inb["reasons"] if x not in dep["reasons"]][:2]
                dep["reasons"] = ([lead] if inb["risk"] >= cfg["watch_threshold"] else []) + extra + dep["reasons"]

    results = []
    # outcomes the owner reported (data/owner_outcomes.json) beat the airline feed
    owner = tracking.owner_outcomes()
    for code, ap_cfg in cfg["airports"].items():
        for i, d in enumerate(days):
            for arriving in (False, True):
                fl, source = flights.schedule(code, d, cfg, arriving, live)
                for f in fl:
                    said = owner.get(f"{d.isoformat()}|{code}|{f['flight']}", "")
                    if re.match(r"cancel|divert", said, re.I) and not re.match(r"cancel|divert", str(f["status"]), re.I):
                        f = {**f, "status": said}
                    r = score(f, code, ap_cfg, d, arriving, source)
                    r["reported"] = bool(said)
                    if said and history.is_cancelled(r["status"]):
                        r["reasons"] = ["Reported cancelled (the airline feed hasn't shown it)"]
                    results.append(r)
    smooth_risk(results, state, now, cfg)
    remember_longer_range(results, now, cfg)
    one_per_day(results, now, cfg)
    link_aircraft(results)
    if cfg.get("record_history") and live.get("date") == today.isoformat():
        history.record_outcomes(results, now)
    if live.get("date") == today.isoformat() and not a.demo:
        try:
            events.record([r for r in results if r["date"] == today.isoformat()], cfg, now, mets, tafs, to_utc)
        except Exception as e:
            print(f"[warn] history log failed: {e}")
    events.publish()
    if not a.demo:
        try:
            tracking.record(results, now, mets,
                            {c: a_.get("wx_station") for c, a_ in cfg["airports"].items()}, to_utc)
        except Exception as e:
            print(f"[warn] forecast tracking failed: {e}")
    if yesterday_status:
        try:
            rows = yesterday_rows(yesterday_status, cfg, today - timedelta(days=1))
            tracking.apply_outcomes(rows)
            events.record(rows, cfg, now, mets, tafs, to_utc)
            events.publish()
            print(f"yesterday's final status: {[(r['flight'], r['status']) for r in rows]}")
        except Exception as e:
            print(f"[warn] yesterday's outcomes failed: {e}")
    tracking.publish(today, now=now)
    try:   # weekly calibration check results, for the weather model test page
        import shutil
        if os.path.exists("data/calibration.json"):
            shutil.copy("data/calibration.json", "docs/calibration.json")
    except Exception as e:
        print(f"[warn] calibration copy: {e}")
    # test page: every weather system's own forecast line per flight (docs/models.html)
    if not a.demo:
        try:
            from . import modelcompare
            models = modelcompare.get_models(cfg, days, quiet)
            lines = modelcompare.score(results, models, cmp_inputs, cfg, now)
            modelcompare.record(results, lines, now)
            with open(tracking.PUBLIC) as fh:
                modelcompare.publish(today, json.load(fh))
            print(f"model comparison: {len(lines)} flights, sources {sorted({s for v in lines.values() for s in v})}")
        except Exception as e:
            print(f"[warn] model comparison failed: {e}")
    # BC highway cameras (DriveBC open data): the list is looked up once a day
    hw_cams = []
    if cfg.get("highway_cams") and not a.demo:
        try:
            from . import hwycams
            allc, _ = weather.cached("drivebc", lambda: {datetime(2000, 1, 1): hwycams.fetch_all()},
                                     fresh_hours=24, keep_hours=24 * 14)
            hw_cams = hwycams.pick(next(iter(allc.values())), cfg["highway_cams"])
            print(f"highway cams: {', '.join(c['label'] for c in hw_cams) or 'none matched'}")
        except Exception as e:
            print(f"[warn] highway cameras: {e}")
    # road reports (closures, incidents, winter conditions) on the highways around the airports
    road_events = []
    if cfg.get("highway_cams") and not a.demo:
        try:
            from . import roads
            ev, _ = weather.cached("open511", lambda: {datetime(2000, 1, 1): roads.fetch()},
                                   fresh_hours=0.4, keep_hours=6)
            raw = next(iter(ev.values()))
            road_events = roads.fresh(raw, datetime.now(timezone.utc))
            print(f"road reports: {len(road_events)} current of {len(raw)}")
        except Exception as e:
            print(f"[warn] road reports: {e}")
    cams = []
    if cfg.get("webcams") and not a.demo:
        try:
            # the resort's page is ~2 MB: read it at most once an hour and reuse the list in between
            cams, _ = weather.cached("redmountain", lambda: {datetime(2000, 1, 1): webcam.frames(cfg["webcams"])},
                                     fresh_hours=1, keep_hours=24)
            cams = next(iter(cams.values()))
        except Exception as e:
            print(f"[warn] webcams failed: {e}")

    os.makedirs("docs", exist_ok=True)
    payload = {"generated": datetime.now(timezone.utc).isoformat(timespec="minutes"),
               "today": today.isoformat(), "demo": a.demo,
               "model": ("learned" if model else "starting-weights"),
               "model_info": {k: model[k] for k in ("flights", "cancellations", "trained")} if model else None,
               "settings": {k: cfg.get(k) for k in ("alert_times", "days_ahead", "alert_threshold", "signup_formspree",
                                                     "status_checks")},
               "airport_wx": {s: aviation.summary(mets.get(s), tafs.get(s)) for s in stations
                              if mets.get(s) or tafs.get(s)},
               "flight_status_checked": live.get("checked") if live.get("date") == today.isoformat() else None,
               "flight_status_last": live.get("checked"),
               "flight_status_by": live.get("checked_by") or {},
               "utc_offset": clock.OFFSET, "day_wx": day_forecast(wx, days, cfg),
               "official": {code: {"name": fc["name"], "updated": fc["updated"], "url": fc["url"],
                                   "warnings": fc["warnings"],
                                   "periods": eccc.period_dates(fc["periods"], today)[:12]}
                            for code, fc in official.items()},
               "weather_updated": (datetime.fromtimestamp(min(v for k, v in weather.FETCHED.items() if k.startswith("gem")),
                                                          timezone.utc).isoformat(timespec="minutes")
                                   if any(k.startswith("gem") for k in weather.FETCHED) else None),
               "notes": notes, "webcams": cams, "airport_cams": cfg.get("airport_cams", []),
               "highway_cams": hw_cams, "road_events": road_events,
               "flights": results, "history_stats": [] if a.demo else _safe_stats(cfg)}
    with open(OUT, "w") as f:
        json.dump(payload, f, indent=1)
    # also embed the data in the page so it works when opened as a plain file
    with open("docs/index.html") as f:
        page = f.read()
    seed = json.dumps(payload).replace("</", "<\\/")
    page = re.sub(r'(<script id="seed" type="application/json">).*?(</script>)',
                  lambda m: m.group(1) + seed + m.group(2), page, count=1, flags=re.S)
    with open("docs/index.html", "w") as f:
        f.write(page)

    # ---- alerts: flights leaving in the next alert_window_hours, once per flight per level ----
    horizon = now + timedelta(hours=cfg.get("alert_window_hours", 30))
    new = []
    # a cancellation found by an airline status check goes out right away, not at the next email time
    if may_email:
        pool = [r for r in results if not r.get("no_forecast")]
    else:
        pool = [r for r in results if sslot and history.is_cancelled(r["status"]) and not r.get("reported")]
    for r in pool:
        dep = datetime.fromisoformat(f"{r['date']}T{r['dep_local']}")
        if not (now <= dep <= horizon) or r["risk"] < cfg["alert_threshold"]:
            continue
        key = f"{r['date']}|{r['flight']}"
        if state["alerts"].get(key) != r["level"]:
            new.append(r)
            state["alerts"][key] = r["level"]
    if new:
        from . import emailfmt
        site = "https://osd2nd.github.io/Flightcancelations/"
        subject, body, html = emailfmt.build(new, today, site)
        if a.no_email:
            print(subject, "\n", body)
        else:
            err = alert.send(subject, body, recipients(), html)
            if err:
                print(f"[warn] email not sent: {err}")
                for r in new:  # try again next email check
                    state["alerts"].pop(f"{r['date']}|{r['flight']}", None)
                payload["notes"].append(f"Email alert could not be sent: {err}. Check the SMTP_USER and "
                                        "SMTP_PASS secrets in the repo settings.")
                with open(OUT, "w") as f:
                    json.dump(payload, f, indent=1)

    if slot:
        state["runs"].append(slot)
    cutoff = (today - timedelta(days=2)).isoformat()
    state = {"alerts": {k: v for k, v in state["alerts"].items() if k.split("|")[0] >= today.isoformat()},
             "runs": [s for s in state["runs"] if s >= cutoff],
             "status_runs": [s for s in state["status_runs"] if s >= cutoff],
             "smooth": {k: v for k, v in state.get("smooth", {}).items() if k.split("|")[0] >= today.isoformat()}}
    os.makedirs("data", exist_ok=True)
    with open(STATE, "w") as f:
        json.dump(state, f, indent=1)
    print(f"{now:%Y-%m-%d %H:%M} local{' (' + slot + ' email check)' if slot else ''}: "
          f"scored {len(results)} flights over {n_days} days, "
          + (f"{len(new)} new alert(s)" if may_email else "no email check due"))


def recipients():
    raw = os.environ.get("ALERT_EMAILS") or os.environ.get("SMTP_USER") or ""
    return [e.strip() for e in raw.replace("\n", ",").split(",") if e.strip()]


def yesterday_rows(status, cfg, day):
    """Turn the airline's answers about yesterday into result-like rows for the history logs."""
    hub = cfg["hub"]["code"]
    preds = tracking._load(f"{tracking.DIR}/{day:%Y-%m}.json")
    rows = []
    for code, dirs in status.items():
        name = cfg["airports"][code]["name"]
        for direction, lst in dirs.items():
            for f in lst:
                p = preds.get(f"{day.isoformat()}|{code}|{f['flight']}", {}).get("p") or [[None, None]]
                rows.append({"schedule_source": "live", "status": f["status"], "dep_local": f["time"],
                             "expected_local": f.get("expected"), "date": day.isoformat(), "flight": f["flight"],
                             "airport": code, "airport_name": name, "airline": f["airline"],
                             "direction": direction, "from": hub if direction == "arr" else code,
                             "to": code if direction == "arr" else hub, "diverted_to": f.get("diverted_to"),
                             "forecast_risk": (p[-1][1] / 100) if p[-1][1] is not None else None,
                             "forecast_reasons": []})
    return rows


def day_forecast(wx, days, cfg, hours=range(7, 20)):
    """Hourly forecast per day for the dashboard's day view: {date: {place: [row, ...]}}."""
    places = {code: a["name"] for code, a in cfg["airports"].items()}
    places["HUB"] = cfg["hub"]["name"]
    rnd = lambda v, n=0: None if v is None else round(v, n)
    out = {}
    for d in days:
        out[d.isoformat()] = day = {}
        for code in places:
            rows = []
            for h in hours:
                r = (wx.get(code) or {}).get(datetime(d.year, d.month, d.day, h))
                if not r:
                    continue
                lv = [r.get(k) for k in ("cloud_cover_925hPa", "cloud_cover_900hPa") if r.get(k) is not None]
                rows.append({"h": f"{h:02d}:00", "low": rnd(r.get("cloud_cover_low")),
                             "valley": rnd(max(lv)) if lv else None, "ridge": rnd(r.get("cloud_cover_850hPa")),
                             "vis": rnd((r.get("visibility") or 0) / 1000, 1) if r.get("visibility") is not None else None,
                             "rain": rnd(r.get("precipitation"), 1), "snow": rnd(r.get("snowfall"), 1),
                             "gust": rnd(r.get("wind_gusts_10m")), "temp": rnd(r.get("temperature_2m")),
                             "smoke": rnd(r.get("pm2_5")),
                             "code": r.get("weather_code")})
            if rows:
                day[code] = {"name": places[code], "rows": rows}
    return out


def _day_name(d, today):
    d = date.fromisoformat(d)
    if d == today: return "today"
    if d == today + timedelta(days=1): return "tomorrow"
    return d.strftime("%a %b %d")


def _safe_stats(cfg):
    try:
        return history.condition_stats(cfg)
    except Exception as e:
        print(f"[warn] history stats skipped: {e}")
        return []


if __name__ == "__main__":
    main()
