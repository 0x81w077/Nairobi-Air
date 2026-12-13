#!/usr/bin/env python3
"""
Download recent hourly weather from Open-Meteo for every AirQo device location and APPEND it to your raw weather file
(DataSets/datapipeline/weather/openmeteo_nairobi_hourly.csv, same columns), ready for your clean_weather.py.

  python download_weather_recent.py --devices-from DataSets/calibrated/clean/pm2_5_calibrated_clean.csv \
      --raw DataSets/datapipeline/weather/openmeteo_nairobi_hourly.csv --start 2026-11-01 [--end 2026-11-16]

Uses the Open-Meteo forecast endpoint with start_date/end_date (works for the last ~92 days, includes today; times in UTC).
Your older rows came from the archive; a backup of the raw file is written before appending, and existing keys are never overwritten.
"""
import argparse, json, shutil, time, urllib.request, urllib.parse, urllib.error
from datetime import date
from pathlib import Path
import pandas as pd

VARS = ["temperature_2m", "relative_humidity_2m", "dew_point_2m", "precipitation", "rain", "wind_speed_10m", "wind_gusts_10m", "wind_direction_10m", "surface_pressure", "cloud_cover"]


def get(base, params, tries=6):
    url = f"{base}/v1/forecast?{urllib.parse.urlencode(params)}"
    for i in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=120) as r: return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                time.sleep(20 * (i + 1)); continue
            raise SystemExit(f"Open-Meteo HTTP {e.code}: {e.read().decode(errors='replace')[:300]}")
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            print(f"  network problem ({type(e).__name__}), retrying..."); time.sleep(10 * (i + 1))
    raise SystemExit("Open-Meteo unreachable after several tries; run the same command again.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--devices-from", required=True); ap.add_argument("--raw", required=True)
    ap.add_argument("--start", required=True); ap.add_argument("--end", default=date.today().isoformat())
    ap.add_argument("--base", default="https://api.open-meteo.com"); ap.add_argument("--batch", type=int, default=20)
    a = ap.parse_args()
    d = pd.read_csv(a.devices_from, usecols=["site_name", "device_name", "latitude", "longitude"]).dropna()
    dev = d.groupby(["site_name", "device_name"])[["latitude", "longitude"]].median().reset_index()
    dev = dev[dev["latitude"].between(-1.6, -1.0) & dev["longitude"].between(36.5, 37.2)]
    loc = dev[["latitude", "longitude"]].round(3).drop_duplicates().reset_index(drop=True)
    print(f"{len(dev)} devices at {len(loc)} distinct locations, {a.start} -> {a.end}")
    frames = []
    for i in range(0, len(loc), a.batch):
        ch = loc.iloc[i:i + a.batch]
        res = get(a.base, {"latitude": ",".join(map(str, ch["latitude"])), "longitude": ",".join(map(str, ch["longitude"])), "hourly": ",".join(VARS),
                           "start_date": a.start, "end_date": a.end, "timezone": "UTC"})
        res = res if isinstance(res, list) else [res]
        for (_, r), blk in zip(ch.iterrows(), res):
            h = pd.DataFrame(blk["hourly"]).rename(columns={"time": "timestamp"})
            h["latitude"], h["longitude"] = r["latitude"], r["longitude"]; frames.append(h)
        print(f"  locations {i+1}-{i+len(ch)} done"); time.sleep(2)
    w = pd.concat(frames)
    dev["_k"] = dev["latitude"].round(3).astype(str) + "|" + dev["longitude"].round(3).astype(str)
    w["_k"] = w["latitude"].astype(str) + "|" + w["longitude"].astype(str)
    out = dev[["site_name", "device_name", "latitude", "longitude", "_k"]].merge(w.drop(columns=["latitude", "longitude"]), on="_k").drop(columns="_k")
    out["timestamp"] = pd.to_datetime(out["timestamp"], utc=True).dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    out = out[["timestamp", "site_name", "device_name", "latitude", "longitude", *VARS]]
    out = out[pd.to_datetime(out["timestamp"], utc=True) <= pd.Timestamp.now(tz="UTC")]   # never store future (forecast) hours as if observed
    raw = Path(a.raw)
    if raw.exists():
        shutil.copy(raw, raw.with_suffix(".csv.bak"))
        old = pd.read_csv(raw, low_memory=False)
        key = ["site_name", "device_name", "timestamp"]
        new = out.merge(old[key].drop_duplicates(), on=key, how="left", indicator=True).query("_merge == 'left_only'").drop(columns="_merge")
        comb = pd.concat([old, new[old.columns]], ignore_index=True)
        print(f"appended {len(new)} new rows to {len(old)} existing ({len(out) - len(new)} already present, kept as they were)")
    else:
        comb = out
    comb.to_csv(raw, index=False)
    print(f"raw weather now {len(comb)} rows, latest {comb['timestamp'].max()}")


if __name__ == "__main__":
    main()
