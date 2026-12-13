#!/usr/bin/env python3
"""
NaiAir map data exporter.  Turns YOUR real data + YOUR trained bundle into the static JSON the map reads.

  python export_map_data.py \
      --bundle  datapipeline/output/naiair_model \
      --pm25 .../pm2_5_calibrated_clean.csv --pm10 .../pm10_calibrated_clean.csv \
      --out     public/api/v1

Reads your two calibrated clean files (pm2_5_calibrated_value / pm10_calibrated_value).
Weather: fetched from Open-Meteo (past 10 days) unless you pass --weather-csv (timestamp + Open-Meteo names, e.g. temperature_2m).
Writes:  stations.json   forecast_latest.json (alias: forecast/latest)   stats.json   grid.json (IDW surface for the map overlay)
Nothing here is invented: a station with no readings in --max-age-hours is marked offline, a station the model
is not reliable for shows its CURRENT AQI only (no forecast), and every number carries its source.
"""
import argparse, json, math, sys
from pathlib import Path
import pandas as pd


def _clean(o):
    """Replace NaN/inf with None so output is strict JSON (browsers reject NaN)."""
    if isinstance(o, float):
        return None if (math.isnan(o) or math.isinf(o)) else o
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    return o


def dumps(o, **kw):
    return json.dumps(_clean(o), allow_nan=False, **kw)

CATS = [(50, "Good"), (100, "Moderate"), (150, "Unhealthy for Sensitive Groups"), (200, "Unhealthy"), (300, "Very Unhealthy"), (10**9, "Hazardous")]
NAIROBI = (-1.286, 36.817)
BBOX = (-1.45, -1.15, 36.65, 37.05)   # S, N, W, E fallback; the map clips to the county polygon itself


def cat(aqi):
    return None if aqi is None else next(n for hi, n in CATS if aqi <= hi)


PM25_BP = [(0, 9.0, 0, 50), (9.1, 35.4, 51, 100), (35.5, 55.4, 101, 150), (55.5, 125.4, 151, 200), (125.5, 225.4, 201, 300), (225.5, 325.4, 301, 500)]


def aqi25(c):
    """US EPA (2024) PM2.5 AQI from a 24 h mean; concentration truncated to 0.1 first, as EPA specifies."""
    if c is None or pd.isna(c): return None
    c = math.floor(float(c) * 10) / 10
    for lo, hi, al, ah in PM25_BP:
        if c <= hi: return int(round((ah - al) / (hi - lo) * (max(c, lo) - lo) + al))
    return 500


def fetch_weather(days=10):
    import urllib.request
    v = "temperature_2m,relative_humidity_2m,dew_point_2m,precipitation,rain,wind_speed_10m,wind_gusts_10m,wind_direction_10m,surface_pressure,cloud_cover"
    url = (f"https://api.open-meteo.com/v1/forecast?latitude={NAIROBI[0]}&longitude={NAIROBI[1]}&hourly={v}"
           f"&past_days={days}&forecast_days=1&timezone=UTC")
    d = json.load(urllib.request.urlopen(url, timeout=60))["hourly"]
    w = pd.DataFrame(d).rename(columns={"time": "timestamp"})
    w["timestamp"] = pd.to_datetime(w["timestamp"], utc=True)
    return w


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bundle", required=True); ap.add_argument("--pm25", required=True, nargs="+", help="pm2_5_calibrated_clean.csv (+ recent_pm2_5.csv)"); ap.add_argument("--pm10", required=True, nargs="+", help="pm10_calibrated_clean.csv (+ recent_pm10.csv)"); ap.add_argument("--out", required=True)
    ap.add_argument("--weather-csv"); ap.add_argument("--max-age-hours", type=float, default=24.0, help="a station is online if its last reading is at most this old at the as-of hour")
    ap.add_argument("--min-share", type=float, default=0.5, help="as-of hour = latest hour when at least this share of stations reported")
    ap.add_argument("--delay-alert-hours", type=float, default=12.0, help="flag the data as delayed when as-of is older than this many hours")
    ap.add_argument("--offline-days", type=float, default=30.0, help="also list stations that have gone silent (shown grey, status offline) if their last reading is at most this many days old; 0 = only stations with readings in the last 12 days")
    ap.add_argument("--now", help="override 'now' (UTC ISO) e.g. when your data ends in the past; default = latest reading in the file")
    a = ap.parse_args()
    bdir = Path(a.bundle); sys.path.insert(0, str(bdir))
    import naiair_infer as ni

    reg = ni.load_registry(bdir); regmap = {s["station_id"]: s for s in reg["stations"]}
    import re
    norm = lambda x: re.sub(r"[^a-z0-9]", "", str(x).lower()).replace("airqo", "", 1)   # airqo-g5146 == airqo_g5146 == g5146
    byn = {norm(k): k for k in regmap}
    def rd(path, col):
        d = pd.read_csv(path, low_memory=False, usecols=lambda c: c in {"datetime", "site_name", "device_name", "latitude", "longitude", col, col.replace("_calibrated_value", "")})
        d["datetime"] = pd.to_datetime(d["datetime"], utc=True, errors="coerce")
        d["val"] = pd.to_numeric(d[col] if col in d else d[col.replace("_calibrated_value", "")], errors="coerce")
        return d.dropna(subset=["datetime", "device_name"])
    a25 = pd.concat([rd(f, "pm2_5_calibrated_value") for f in a.pm25]); a10 = pd.concat([rd(f, "pm10_calibrated_value") for f in a.pm10])
    # coordinates are missing on ~1/3 of rows: take each device's median over the rows that have them, then keep ALL readings
    co = pd.concat([a25, a10]).dropna(subset=["latitude", "longitude"]).groupby("device_name")[["latitude", "longitude"]].median()
    k = ["device_name", "site_name", "datetime"]
    df = (a25.groupby(k)["val"].mean().rename("pm2_5").to_frame().join(a10.groupby(k)["val"].mean().rename("pm10"), how="outer").reset_index())
    df = df.join(co, on="device_name")
    skipped = sorted(df.loc[df["latitude"].isna(), "device_name"].unique()); df = df.dropna(subset=["latitude", "longitude"])
    if skipped: print(f"Skipped {len(skipped)} devices with no coordinates anywhere: {skipped[:8]}")
    pm10 = "pm10"
    newest = df["datetime"].max()                                   # newest reading anywhere in the files
    now = pd.Timestamp(a.now, tz="UTC") if a.now else newest         # data window: every station keeps its readings up to here
    clock = pd.Timestamp(a.now, tz="UTC") if a.now else pd.Timestamp.now(tz="UTC")
    # A calibration result below -1 µg/m³ is materially invalid. Tiny negative
    # roundoff down to -1 is kept at a 0.1 µg/m³ floor instead of being clipped
    # to zero, which would make a failed calibration look like clean air.
    for col in ("pm2_5", "pm10"):
        df.loc[df[col] < -1.0, col] = pd.NA
        tiny_negative = df[col].between(-1.0, 0, inclusive="left")
        df.loc[tiny_negative, col] = 0.1

    # Flag a device only when its last 24 valid hourly PM2.5 observations are
    # present and all the same. The flag is carried into every export below.
    qc_by_dev, qc_window_start = {}, {}
    upto = df[df["datetime"] <= now]
    for dev, group in upto.dropna(subset=["pm2_5"]).sort_values("datetime").groupby("device_name"):
        window = group.tail(24)
        if len(window) == 24 and window["pm2_5"].nunique() == 1:
            value = float(window["pm2_5"].iloc[0])
            qc_by_dev[dev] = "stuck_zero" if value == 0 else "stuck_value"
            qc_window_start[dev] = window["datetime"].iloc[0]
    for dev, start in qc_window_start.items():
        # Null the stuck interval before preparation, interpolation and forecast.
        mask = (df["device_name"].eq(dev) & df["datetime"].ge(start) & df["datetime"].le(now))
        df.loc[mask, ["pm2_5", "pm10"]] = pd.NA
    # "as of" = the latest hour at which at least --min-share of the stations reported, so a handful of fast
    # stations cannot make the whole city look offline when AirQo's calibrated feed is delayed for the rest.
    if a.now:
        ref, share_at_ref = now, None
    else:
        n_active = df[df["datetime"] > newest - pd.Timedelta(days=30)]["device_name"].nunique()
        per_hour = df[(df["datetime"] > newest - pd.Timedelta(days=7)) & df["pm2_5"].notna()].groupby("datetime")["device_name"].nunique()
        good = per_hour[per_hour >= a.min_share * max(n_active, 1)]
        ref = good.index.max() if len(good) else newest
        share_at_ref = round(float(per_hour.get(ref, 0)) / max(n_active, 1), 2)
    delay_h = round(max(0.0, (clock - ref).total_seconds() / 3600), 1)
    print(f"as_of {ref} (newest reading {newest}); data delay {delay_h} h; share of stations reporting at as_of: {share_at_ref}")
    wx = pd.read_csv(a.weather_csv) if a.weather_csv else fetch_weather()
    if "timestamp" not in wx: wx = wx.rename(columns={wx.columns[0]: "timestamp"})
    wx["timestamp"] = pd.to_datetime(wx["timestamp"], utc=True)
    wx_raw = wx.copy()
    wx = wx.drop(columns=[c for c in ("site_name", "device_name", "latitude", "longitude") if c in wx]).groupby("timestamp").mean(numeric_only=True).reset_index()  # one city-wide series

    # one device per site: the one with most hours in the last 30 days
    recent = df[df["datetime"] > now - pd.Timedelta(days=30)]
    cnt = recent.groupby(["site_name", "device_name"])["pm2_5"].count().reset_index().sort_values("pm2_5", ascending=False).drop_duplicates("site_name")
    stations, fc_rows, pts25, pts_aqi, history = [], [], [], [], {}
    h30 = {}; h30_end = now.floor("h"); h30_idx = pd.date_range(h30_end - pd.Timedelta(hours=30 * 24 - 1 + 23), h30_end, freq="h")   # 23 h of lead-in for the 24 h mean
    def h30_entry(site, dev):
        """30 days hourly for one device (common start for every station); built for EVERY station with readings in the window."""
        hh = df[(df["device_name"] == dev) & (df["datetime"] > h30_idx[0] - pd.Timedelta(hours=1)) & (df["datetime"] <= h30_idx[-1])]
        hh = hh.drop_duplicates("datetime").set_index("datetime")[["pm2_5", "pm10"]].reindex(h30_idx)
        roll = hh["pm2_5"].rolling(24, min_periods=18).mean().iloc[23:]
        qc_start = qc_window_start.get(dev)
        if qc_start is not None:
            # QC applies to exported history too, including rolling AQI windows.
            bad_hours = roll.index >= qc_start
            roll.loc[bad_hours] = pd.NA
            hh.loc[hh.index >= qc_start, ["pm2_5", "pm10"]] = pd.NA
        dd = df[df["device_name"] == dev]
        return {"site_name": site, "lat": round(float(dd["latitude"].median()), 5), "lon": round(float(dd["longitude"].median()), 5),
                "pm25": [None if pd.isna(v) else round(float(v), 1) for v in hh["pm2_5"].iloc[23:]],
                "pm10": [None if pd.isna(v) else round(float(v), 1) for v in hh["pm10"].iloc[23:]],
                "aqi": [aqi25(v) for v in roll]}

    for _, row in cnt.iterrows():
        site, dev = row["site_name"], row["device_name"]
        sid = byn.get(norm(dev), str(dev).lower())
        h30_err = None
        try:                                                     # 30-day replay history FIRST, so stations that went silent are still included
            h30[sid] = h30_entry(site, dev)
        except Exception as e:
            h30_err = f"{type(e).__name__}: {e}"
        g = df[(df["device_name"] == dev) & (df["datetime"] > now - pd.Timedelta(days=12)) & (df["datetime"] <= now)]
        if g.empty:
            # silent for 12+ days: keep it on the map as an offline (grey) station instead of dropping it
            alld = df[(df["device_name"] == dev) & (df["datetime"] <= now)]
            if a.offline_days > 0 and len(alld) and (now - alld["datetime"].max()) <= pd.Timedelta(days=a.offline_days):
                last = alld["datetime"].max()
                rec = {"id": sid, "site_name": site, "lat": float(alld["latitude"].median()), "lon": float(alld["longitude"].median()),
                       "source": "AirQo", "last_reading_at": last.isoformat(), "data_age_hours": round(max(0.0, (ref - last).total_seconds() / 3600), 1),
                       "status": "offline", "reliability": regmap.get(sid, {}).get("reliability", "Not available"),
                       "now": None, "tomorrow": None, "alert": None, "hours_last_8d": 0, "forecast_note": "Station offline",
                       "aqi_note": "No readings for several days"}
                if h30_err: rec["history30_error"] = h30_err
                stations.append(rec)
            continue
        lat, lon = float(g["latitude"].median()), float(g["longitude"].median())
        last = g["datetime"].max(); age = max(0.0, (ref - last).total_seconds() / 3600)   # age at the as-of hour
        rec = {"id": sid, "site_name": site, "lat": lat, "lon": lon, "source": "AirQo", "last_reading_at": last.isoformat(),
               "data_age_hours": round(age, 1), "status": "online" if age <= a.max_age_hours else "offline",
               "reliability": regmap.get(sid, {}).get("reliability", "Not available"), "now": None, "tomorrow": None, "alert": None}
        qc = qc_by_dev.get(dev)
        if qc:
            rec.update({"qc": qc, "qc_note": "Sensor reporting zero; excluded"})
        pm = g.rename(columns={"datetime": "timestamp", "pm2_5": "pm25", pm10: "pm10"})[["timestamp", "pm25", "pm10"]]
        try:
            frame = ni.prepare_live_frame(pm, wx)
            hf = frame[frame["timestamp"] <= now].tail(168)             # last 7 days, hourly
            if len(hf):
                if dev in qc_window_start:
                    hf.loc[hf["timestamp"] >= qc_window_start[dev], ["pm25", "pm10", "pm25_24h", "aqi"]] = pd.NA
                rnd = lambda col, d: [None if pd.isna(v) else round(float(v), d) for v in hf[col]]
                history[sid] = {"site_name": site, "start": hf["timestamp"].iloc[0].isoformat(), "step_hours": 1,
                                "pm25": rnd("pm25", 1), "pm10": rnd("pm10", 1), "aqi": rnd("aqi", 0)}
            last_aqi = frame[frame["aqi"].notna()]
            if len(last_aqi):
                r = last_aqi.iloc[-1]
                rec["now"] = {"aqi": round(float(r["aqi"]), 0), "category": cat(float(r["aqi"])),
                              "pm25": None if pd.isna(r["pm25"]) else round(float(r["pm25"]), 1),
                              "pm10": None if pd.isna(r["pm10"]) else round(float(r["pm10"]), 1),
                              "pm25_24h": None if pd.isna(r["pm25_24h"]) else round(float(r["pm25_24h"]), 1),
                              "at": r["timestamp"].isoformat()}
            if not qc and sid in regmap and rec["reliability"] in ("Reliable", "Use with care") and rec["status"] == "online":
                f = ni.forecast(ni.load_bundle(bdir, sid), frame)
                if f.get("status") != "ok":
                    rec["forecast_note"] = "Not enough recent readings to forecast"
                if f.get("status") == "ok":
                    tt = pd.Timestamp(f["target_time"]); tt = tt.tz_localize("UTC") if tt.tzinfo is None else tt.tz_convert("UTC")
                    if tt <= clock:                                  # never show a "tomorrow" that is already in the past
                        rec["forecast_note"] = "Forecast is out of date because newer readings are delayed"
                    else:
                        rec["tomorrow"] = {**f["forecast"], "target_time": f["target_time"], "method": f["method_used"],
                                           "degraded_inputs": f["degraded_inputs"]}
                        rec["alert"] = f["alert"]
        except Exception as e:                                 # a single bad station must not break the export
            rec["error"] = f"{type(e).__name__}: {e}"
        if h30_err: rec["history30_error"] = h30_err
        rec["hours_last_8d"] = int(g[g["datetime"] > now - pd.Timedelta(days=8)]["pm2_5"].notna().sum())
        # online but no usable AQI: say so, so the map can show "not enough recent hourly readings" instead of grey/old numbers
        if rec["status"] == "online" and (rec["now"] is None or pd.Timestamp(rec["now"]["at"]) < ref - pd.Timedelta(hours=24)):
            rec["aqi_note"] = "Online, but not enough recent hourly readings for a 24 h AQI"
            rec["now"] = None
        if qc:
            rec["now"] = {"aqi": None, "category": None, "pm25": None, "pm10": None, "pm25_24h": None,
                          "at": last.isoformat()}
            rec["tomorrow"] = None
            rec["alert"] = None
            rec["forecast_note"] = "Sensor reporting zero; excluded"
        if rec["tomorrow"] is None and "forecast_note" not in rec:
            rec["forecast_note"] = {"Not better than a guess": "Model is not better than a simple guess at this station",
                                    "Not available": "No forecast model for this station"}.get(rec["reliability"], "Station offline" if rec["status"] != "online" else "No forecast")
        stations.append(rec)
        if rec["now"] and rec["status"] == "online" and not qc:
            pv = rec["now"]["pm25"] if rec["now"]["pm25"] is not None else rec["now"]["pm25_24h"]
            if pv is not None: pts25.append((lat, lon, pv))
            pts_aqi.append((lat, lon, rec["now"]["aqi"]))

    # IDW surfaces (what the map shows between stations); each cell says how far the nearest station is
    def gridify(points, n=36):
        cells = []
        for i in range(n):
            for j in range(n):
                la = BBOX[0] + (BBOX[1] - BBOX[0]) * i / (n - 1); lo = BBOX[2] + (BBOX[3] - BBOX[2]) * j / (n - 1)
                est, km, conf = ni.idw_estimate(points, la, lo, power=2.0, max_km=6.0)
                if est is not None: cells.append({"lat": round(la, 4), "lon": round(lo, 4), "aqi": round(est), "nearest_km": round(km, 2), "confidence": round(conf, 2)})
        return cells
    grid = gridify(pts_aqi)
    pts_tom = [(x["lat"], x["lon"], x["tomorrow"]["aqi"]) for x in stations if x["tomorrow"] and x["tomorrow"].get("aqi") is not None]
    grid_tom = gridify(pts_tom) if len(pts_tom) >= 3 else []   # only forecast stations feed it; fewer than 3 -> no surface

    # city-wide wind from the raw per-site weather (vector mean, so 350 and 10 degrees do not average to 180)
    import numpy as np
    w = wx_raw[wx_raw["timestamp"] <= now].dropna(subset=["wind_speed_10m", "wind_direction_10m"]).copy()
    rad = np.deg2rad(w["wind_direction_10m"]); w["u"] = -w["wind_speed_10m"] * np.sin(rad); w["v"] = -w["wind_speed_10m"] * np.cos(rad)
    wg = w.groupby("timestamp").agg(speed=("wind_speed_10m", "mean"), gust=("wind_gusts_10m", "mean"), u=("u", "mean"), v=("v", "mean")).reset_index().tail(24)
    wind_rows = [{"t": r.timestamp.isoformat(), "speed_kmh": round(float(r.speed), 1), "gust_kmh": None if pd.isna(r.gust) else round(float(r.gust), 1),
                  "from_deg": round(float((np.degrees(np.arctan2(-r.u, -r.v))) % 360), 0)} for r in wg.itertuples()]

    out = Path(a.out); (out / "forecast").mkdir(parents=True, exist_ok=True)
    gen = pd.Timestamp.now(tz="UTC").isoformat()
    meta = {"generated_at": gen, "as_of": ref.isoformat(), "newest_reading_at": newest.isoformat(),
            "data_delay_hours": delay_h, "delayed": bool(delay_h > a.delay_alert_hours), "share_reporting_at_as_of": share_at_ref,
            "delay_note": ("AirQo has not published newer calibrated readings for most stations; values shown are from the as-of time."
                           if delay_h > a.delay_alert_hours else None),
            "aqi_scale": reg.get("aqi_scale"), "horizon_hours": reg.get("horizon_hours"),
            "note": "Research forecast, not an official index. Between-station values are estimates (inverse-distance weighting)."}
    (out / "stations.json").write_text(dumps({**meta, "stations": stations}, indent=1), encoding="utf-8")
    fl = {**meta, "stations": [{"id": s["id"], "site_name": s["site_name"], "lat": s["lat"], "lon": s["lon"], "reliability": s["reliability"],
                                "now": s["now"], "tomorrow": s["tomorrow"], "alert": s["alert"]} for s in stations if s["tomorrow"]]}
    (out / "forecast_latest.json").write_text(dumps(fl, indent=1), encoding="utf-8")
    (out / "forecast" / "latest.json").write_text(dumps(fl, indent=1), encoding="utf-8")
    (out / "grid.json").write_text(dumps({**meta, "cells": grid}), encoding="utf-8")
    (out / "grid_tomorrow.json").write_text(dumps({**meta, "target": "tomorrow", "built_from_stations": len(pts_tom), "cells": grid_tom}), encoding="utf-8")
    (out / "history_30d.json").write_text(dumps({**meta, "step_hours": 1, "start": h30_idx[23].isoformat(), "end": h30_end.isoformat(), "hours": len(h30_idx) - 23,
                                                      "stations_included": len(h30), "note": "Hourly values (every station with readings in the window, null where missing); lat/lon per station; aqi = US EPA from the 24 h trailing mean (needs 18 of 24 hours), null when not enough readings.",
                                                      "stations": h30}, separators=(",", ":")), encoding="utf-8")
    (out / "history.json").write_text(dumps({**meta, "step_hours": 1, "stations": history}), encoding="utf-8")
    (out / "wind.json").write_text(dumps({**meta, "units": {"speed": "km/h (Open-Meteo default)", "from_deg": "direction the wind comes FROM, degrees clockwise from north"},
                                              "latest": wind_rows[-1] if wind_rows else None, "last_24h": wind_rows}), encoding="utf-8")
    on = [s for s in stations if s["status"] == "online"]
    reporting = [s for s in on if s.get("now") and s["now"].get("pm25") is not None and not s.get("qc")]
    with_aqi = [s for s in on if s.get("now") and s["now"].get("aqi") is not None and not s.get("qc")]
    stats = {**meta, "stations_total": len(stations), "stations_online": len(on), "stations_offline": len(stations) - len(on), "stations_with_forecast": len(fl["stations"]),
             "stations_reporting": sum(bool(s.get("now") and s["now"].get("pm25") is not None and not s.get("qc")) for s in stations),
             "citywide_pm25_mean": round(sum(p[2] for p in pts25) / len(pts25), 1) if pts25 else None,
             "lowest_now": min(reporting, key=lambda s: s["now"]["pm25"])["site_name"] if reporting else None,
             "highest_now": max(reporting, key=lambda s: s["now"]["pm25"])["site_name"] if reporting else None,
             "worst_now": max(with_aqi, key=lambda s: s["now"]["aqi"])["site_name"] if with_aqi else None}
    (out / "stats.json").write_text(dumps(stats, indent=1), encoding="utf-8")
    print(dumps(stats, indent=1))


if __name__ == "__main__":
    main()
