"""Clean AirQo PM2.5/PM10 exports and derive a rolling US-EPA AQI for Nairobi.

Concentrations are µg/m³. AQI is derived from trailing 24-hour means and is
available only when at least 18 hourly observations exist in that window.
Calibrated readings take precedence; raw readings fill only missing timestamps.
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]

# US EPA AQI breakpoints. PM2.5 values reflect the 2024 AQI update; PM10
# breakpoints are unchanged. EPA truncates PM2.5 to 0.1 and PM10 to integers.
BREAKPOINTS = {
    "pm2.5": [(0, 9.0, 0, 50), (9.1, 35.4, 51, 100),
              (35.5, 55.4, 101, 150), (55.5, 125.4, 151, 200),
              (125.5, 225.4, 201, 300), (225.5, 325.4, 301, 500)],
    "pm10": [(0, 54, 0, 50), (55, 154, 51, 100), (155, 254, 101, 150),
             (255, 354, 151, 200), (355, 424, 201, 300),
             (425, 604, 301, 500)],
}


def calculate_subindex(concentration: float, parameter: str) -> float:
    """Linear AQI interpolation; input must already be period-averaged."""
    if pd.isna(concentration) or concentration < 0:
        return np.nan
    bp = BREAKPOINTS[parameter]
    value = np.floor(concentration * 10) / 10 if parameter == "pm2.5" else np.floor(concentration)
    for c_lo, c_hi, i_lo, i_hi in bp:
        if c_lo <= value <= c_hi:
            return float(np.floor((i_hi - i_lo) / (c_hi - c_lo) * (value - c_lo) + i_lo + 0.5))
    if value > bp[-1][1]:
        return 500.0
    return np.nan


def aqi_category(aqi: float) -> str:
    if pd.isna(aqi):
        return "Unavailable"
    if aqi <= 50:
        return "Good"
    if aqi <= 100:
        return "Moderate"
    if aqi <= 150:
        return "Unhealthy for Sensitive Groups"
    if aqi <= 200:
        return "Unhealthy"
    if aqi <= 300:
        return "Very Unhealthy"
    return "Hazardous"


def read_exports(folder: Path, parameter: str, calibrated: bool) -> pd.DataFrame:
    """Read one set of AirQo exports, adapting calibrated/raw field names."""
    frames = []
    stem = "pm2_5" if parameter == "pm2.5" else "pm10"
    for path in sorted(folder.glob("*.csv")):
        frame = pd.read_csv(path, low_memory=False)
        value_candidates = ([f"{stem}_calibrated_value", stem] if calibrated else [stem])
        value_col = next((name for name in value_candidates if name in frame), None)
        if "datetime" not in frame or value_col is None:
            continue
        data = pd.DataFrame({
            "timestamp": pd.to_datetime(frame["datetime"], utc=True, errors="coerce"),
            "site_name": frame.get("site_name", "Unknown site").astype("string").fillna("Unknown site"),
            "device_name": frame.get("device_name", "Unknown device").astype("string").fillna("Unknown device"),
            "parameter": parameter,
            "value": pd.to_numeric(frame[value_col], errors="coerce"),
            "humidity": pd.to_numeric(frame.get("humidity"), errors="coerce"),
            "temperature": pd.to_numeric(frame.get("temperature"), errors="coerce"),
            "latitude": pd.to_numeric(frame.get("latitude"), errors="coerce"),
            "longitude": pd.to_numeric(frame.get("longitude"), errors="coerce"),
            "source": "calibrated" if calibrated else "raw",
            "source_file": path.name,
        })
        frames.append(data)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def prepare_hourly(root: Path = ROOT) -> pd.DataFrame:
    """Load, validate, prioritize, align and calculate hourly rolling AQI."""
    data = []
    for parameter, cal_dir, raw_dir in [
        ("pm2.5", root / "calibrated/pm_2.5", root / "raw_2.5pm"),
        ("pm10", root / "calibrated/pm_10", root / "raw_10pm"),
    ]:
        data.extend([read_exports(cal_dir, parameter, True), read_exports(raw_dir, parameter, False)])
    observations = pd.concat([d for d in data if not d.empty], ignore_index=True)
    # Negative calibration roundoff is not a true zero; retain tiny negatives
    # as 0.1 µg/m³ and discard values below the -1 µg/m³ tolerance.
    observations.loc[observations["value"] < -1.0, "value"] = np.nan
    tiny_negative = observations["value"].between(-1.0, 0, inclusive="left")
    observations.loc[tiny_negative, "value"] = 0.1
    # Drop impossible concentrations and sentinel coordinates; do not treat
    # lat/lon as identifiers because exports can contain placeholder zeros.
    observations = observations.dropna(subset=["timestamp", "value"])
    observations = observations[observations["value"].between(0, 2000)]
    observations["site_name"] = observations["site_name"].str.strip()
    observations["device_name"] = observations["device_name"].str.strip()
    observations["source_rank"] = observations["source"].map({"calibrated": 0, "raw": 1})
    keys = ["timestamp", "site_name", "device_name", "parameter"]
    observations = (observations.sort_values(["source_rank", "source_file"])
                    .drop_duplicates(keys, keep="first"))
    wide = observations.pivot(index=["timestamp", "site_name", "device_name"],
                              columns="parameter", values="value").reset_index()
    wide.columns.name = None
    for col in ("pm2.5", "pm10"):
        if col not in wide:
            wide[col] = np.nan
    wide = wide.sort_values(["site_name", "device_name", "timestamp"])
    outputs = []
    for (site, device), group in wide.groupby(["site_name", "device_name"], dropna=False, sort=False):
        g = group.set_index("timestamp").sort_index()
        # Hourly resampling avoids treating irregular sub-hour readings as a
        # sequence of equally spaced model observations.
        hourly = g[["pm2.5", "pm10"]].resample("1h").mean()
        recent_valid = hourly["pm2.5"].dropna().tail(24)
        if len(recent_valid) == 24 and recent_valid.nunique() == 1:
            # Keep earlier valid history, but prevent stuck hours from becoming
            # labels or inputs in downstream model training.
            hourly.loc[recent_valid.index[0]:, ["pm2.5", "pm10"]] = np.nan
        rolling = hourly.rolling("24h", min_periods=18).mean()
        sub25 = rolling["pm2.5"].map(lambda x: calculate_subindex(x, "pm2.5"))
        sub10 = rolling["pm10"].map(lambda x: calculate_subindex(x, "pm10"))
        result = hourly.join(rolling.add_suffix("_24h"))
        result["aqi_pm25"] = sub25
        result["aqi_pm10"] = sub10
        result["aqi"] = result[["aqi_pm25", "aqi_pm10"]].max(axis=1, skipna=True)
        result.loc[result[["aqi_pm25", "aqi_pm10"]].isna().all(axis=1), "aqi"] = np.nan
        result["aqi_category"] = result["aqi"].map(aqi_category)
        result["site_name"] = site
        result["device_name"] = device
        result["timestamp"] = result.index
        outputs.append(result.reset_index(drop=True))
    return pd.concat(outputs, ignore_index=True).sort_values(["site_name", "device_name", "timestamp"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--output", type=Path, default=ROOT / "datapipeline/output/nairobi_hourly_aqi.csv")
    args = parser.parse_args()
    result = prepare_hourly(args.root)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    result.to_csv(args.output, index=False)
    print(f"Saved {len(result):,} hourly site/device rows to {args.output}")
    print(f"AQI rows with valid 24-hour coverage: {result.aqi.notna().sum():,}")


if __name__ == "__main__":
    main()
