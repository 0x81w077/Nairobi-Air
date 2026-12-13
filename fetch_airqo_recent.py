#!/usr/bin/env python3
"""
Download recent hourly PM2.5 / PM10 from the AirQo API (data-download endpoint) for the devices in your clean files.

  export AIRQO_TOKEN=...        (fish:  set -x AIRQO_TOKEN ...)      <- never paste the token into code or chat
  python fetch_airqo_recent.py --devices-from DataSets/calibrated/clean/pm2_5_calibrated_clean.csv \
      --start 2026-11-02T00:00:00Z --out DataSets/calibrated/recent

Writes two files in the SAME column layout as your AirQo exports (network, pm2_5_calibrated_value, pm2_5, humidity, latitude, longitude,
temperature, datetime, site_name, device_name, frequency) into --pm25-dir and --pm10-dir (your calibrated/pm_2.5 and calibrated/pm_10 folders),
so your own clean_calibrated.py can be rerun unchanged. The API returns the calibrated value only, so the raw 'pm2_5'/'pm10' column is left empty.
Docs: https://platform.airqo.net/docs/api/for-cities/historical-data/  (POST /api/v3/public/analytics/data-download,
token as ?token=, hourly, cursor pagination via metadata.next / metadata.has_more, 10 requests/min, max 365 days per request).
"""
import argparse, json, os, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone
from pathlib import Path
import pandas as pd

URL = "/api/v3/public/analytics/data-download"


def post(base, token, body, tries=6):
    req = urllib.request.Request(f"{base}{URL}?token={token}", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
    for i in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            msg = e.read().decode(errors="replace")[:300]
            if e.code in (429, 500, 502, 503, 504) and i < tries - 1:
                time.sleep(15 * (i + 1)); continue
            sys.exit(f"HTTP {e.code} from AirQo: {msg}")   # token is never printed
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:   # includes read timeouts and dropped connections
            if i < tries - 1:
                print(f"  network problem ({type(e).__name__}), retrying in {10*(i+1)}s..."); time.sleep(10 * (i + 1)); continue
            sys.exit(f"Network error after {tries} tries: {e}. Run the same command again: finished batches are kept.")


def style_of(folder, skip=None):
    """Copy the date text style of the newest existing export in the folder (a mixed style makes pandas turn rows into NaT in clean_calibrated.py)."""
    import re
    for f in sorted(Path(folder).glob("*.csv"), reverse=True):
        if skip and f.name == skip: continue          # never copy the style of the file we are about to overwrite
        try:
            v = str(pd.read_csv(f, usecols=["datetime"], nrows=1)["datetime"].iloc[0])
        except Exception:
            continue
        sep = "T" if "T" in v else " "
        suf = "Z" if v.endswith("Z") else ("+00:00" if v.endswith("+00:00") else "")
        frac = ".%f" if re.search(r"\d\.\d", v) else ""
        fmt = f"%Y-%m-%d{sep}%H:%M:%S{frac}{suf}"
        print(f"  date style copied from {f.name}: {v!r} -> {fmt}")
        return fmt
    return "%Y-%m-%dT%H:%M:%SZ"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True); ap.add_argument("--end", default=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00:00Z"))
    ap.add_argument("--devices-from", required=True, help="a clean csv with a device_name column"); ap.add_argument("--out", required=True, help="scratch folder for resume batches")
    ap.add_argument("--pm25-dir", required=True); ap.add_argument("--pm10-dir", required=True)
    ap.add_argument("--batch", type=int, default=15, help="devices per request"); ap.add_argument("--base", default="https://api.airqo.net")
    ap.add_argument("--pause", type=float, default=7.0, help="seconds between requests (limit is 10/min)")
    a = ap.parse_args()
    token = os.environ.get("AIRQO_TOKEN") or sys.exit("Set AIRQO_TOKEN first (see the top of this file).")
    devs = sorted(pd.read_csv(a.devices_from, usecols=["device_name"])["device_name"].dropna().unique())
    print(f"{len(devs)} devices, {a.start} -> {a.end}")
    rows = []
    cache = Path(a.out) / "_batches"; cache.mkdir(parents=True, exist_ok=True)
    import hashlib
    tag = hashlib.md5(f"{a.start}|{a.end}".encode()).hexdigest()[:8]    # a different date range never reuses old batches
    for i in range(0, len(devs), a.batch):
        chunk = devs[i:i + a.batch]; cursor = None
        cf = cache / f"{tag}_{i:04d}.json"
        if cf.exists():
            got = json.loads(cf.read_text()); rows += got; print(f"  devices {i+1}-{i+len(chunk)}: {len(got)} rows (from earlier run)"); continue
        batch_rows = []
        while True:
            body = {"network": "airqo", "startDateTime": a.start, "endDateTime": a.end, "datatype": "calibrated", "downloadType": "json",
                    "frequency": "hourly", "device_names": chunk, "pollutants": ["pm2_5", "pm10"], "metaDataFields": ["latitude", "longitude"], "weatherFields": ["temperature", "humidity"]}
            if cursor: body["cursor"] = cursor
            res = post(a.base, token, body); time.sleep(a.pause)
            data = res.get("data") or []; batch_rows += data
            md = res.get("metadata") or {}
            print(f"  devices {i+1}-{i+len(chunk)}: +{len(data)} rows")
            if md.get("has_more") and md.get("next"): cursor = md["next"]
            else: break
        cf.write_text(json.dumps(batch_rows)); rows += batch_rows
    if not rows: sys.exit("No rows returned. Check the dates, the token tier (Standard or above) and the device names.")
    df = pd.DataFrame(rows)
    df["datetime"] = pd.to_datetime(df["datetime"], utc=True, errors="coerce")
    for c in ("network", "frequency", "humidity", "temperature", "latitude", "longitude"):
        if c not in df: df[c] = pd.NA
    df["network"] = df["network"].fillna("airqo"); df["frequency"] = df["frequency"].fillna("hourly")
    s0 = pd.Timestamp(a.start).strftime("%Y-%m-%d"); e0 = pd.Timestamp(a.end).strftime("%Y-%m-%d")
    for col, folder in (("pm2_5", a.pm25_dir), ("pm10", a.pm10_dir)):
        d = df.dropna(subset=["datetime", col]).drop_duplicates(["device_name", "datetime"]).copy()
        d[f"{col}_calibrated_value"] = d[col]; d[col] = pd.NA
        d["datetime"] = d["datetime"].dt.strftime(style_of(folder, skip=f"air-quality-data-{s0}-to-{e0}.csv"))
        cols = ["network", f"{col}_calibrated_value", col, "humidity", "latitude", "longitude", "temperature", "datetime", "site_name", "device_name", "frequency"]
        Path(folder).mkdir(parents=True, exist_ok=True)
        path = Path(folder) / f"air-quality-data-{s0}-to-{e0}.csv"
        d[cols].to_csv(path, index=False)
        print(f"{col}: {len(d)} rows, {d['device_name'].nunique()} devices, {d['datetime'].min()} -> {d['datetime'].max()}  ->  {path}")


if __name__ == "__main__":
    main()
