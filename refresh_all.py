#!/usr/bin/env python3
"""
One command that refreshes everything the map shows, in order, stopping at the first failure:
  1 download recent AirQo PM2.5/PM10 (API, needs AIRQO_TOKEN)      -> DataSets/calibrated/pm_2.5 and pm_10
  2 your clean_calibrated.py                                        -> DataSets/calibrated/clean/*.csv
  3 download recent Open-Meteo weather for every device location    -> appended to openmeteo_nairobi_hourly.csv
  4 your clean_weather.py                                           -> openmeteo_nairobi_hourly_clean.csv
  5 export_map_data.py (your trained models)                        -> public/api/v1/*.json

  python refresh_all.py --root DataSets --out public/api/v1            (start date is worked out from your clean file)
Options: --start 2026-11-02 (override), --skip-download (steps 2,4,5 only), --base-airqo/--base-weather (testing).
"""
import argparse, subprocess, sys
from pathlib import Path
import pandas as pd

HERE = Path(__file__).resolve().parent


def run(cmd):
    print("\n$", " ".join(str(c) for c in cmd), flush=True)
    r = subprocess.run([str(c) for c in cmd])
    if r.returncode != 0: sys.exit(f"STOPPED: step failed (exit {r.returncode}). Fix it and run the same command again; finished downloads are reused.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="DataSets"); ap.add_argument("--out", default="public/api/v1")
    ap.add_argument("--bundle"); ap.add_argument("--start"); ap.add_argument("--skip-download", action="store_true")
    ap.add_argument("--base-airqo", default="https://api.airqo.net"); ap.add_argument("--base-weather", default="https://api.open-meteo.com")
    a = ap.parse_args()
    root = Path(a.root); bundle = a.bundle or str(root / "datapipeline/output/naiair_model")
    c25 = root / "calibrated/clean/pm2_5_calibrated_clean.csv"; c10 = root / "calibrated/clean/pm10_calibrated_clean.csv"
    raw_w = root / "datapipeline/weather/openmeteo_nairobi_hourly.csv"; clean_w = root / "datapipeline/weather/openmeteo_nairobi_hourly_clean.csv"
    py = sys.executable
    if not a.skip_download:
        if a.start: start = a.start
        else:   # two days before the newest clean reading, so edges overlap and the cleaner's duplicate rule decides
            last = pd.to_datetime(pd.read_csv(c25, usecols=["datetime"])["datetime"], utc=True).max()
            start = (last - pd.Timedelta(days=2)).strftime("%Y-%m-%d")
        print(f"Refreshing from {start}")
        run([py, HERE / "fetch_airqo_recent.py", "--devices-from", c25, "--start", f"{start}T00:00:00Z", "--out", root / "calibrated/_recent_batches",
             "--pm25-dir", root / "calibrated/pm_2.5", "--pm10-dir", root / "calibrated/pm_10", "--base", a.base_airqo])
    run([py, root / "datapipeline/clean_calibrated.py", "--root", root, "--output-dir", root / "calibrated/clean"])
    if not a.skip_download:
        run([py, HERE / "download_weather_recent.py", "--devices-from", c25, "--raw", raw_w, "--start", start, "--base", a.base_weather])
    run([py, root / "datapipeline/clean_weather.py", "--input", raw_w, "--output", clean_w])
    run([py, HERE / "export_map_data.py", "--bundle", bundle, "--pm25", c25, "--pm10", c10, "--weather-csv", clean_w, "--out", a.out])
    print("\nDone. Copy/serve", a.out, "to the frontend's public/api/v1.")


if __name__ == "__main__":
    main()
