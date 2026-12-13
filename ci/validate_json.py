#!/usr/bin/env python3
"""Strict check of the exported data. Exit 1 on any problem, so nothing bad is uploaded."""
import json, sys
from pathlib import Path

REQUIRED = ["stations.json", "forecast_latest.json", "grid.json",
            "grid_tomorrow.json", "history.json", "stats.json", "wind.json"]
MIN_STATIONS = 10


def reject(x):
    raise ValueError("non-finite constant " + x)


def main(root):
    root = Path(root)
    errs = []
    files = [p for p in root.rglob("*") if p.suffix in (".json", ".geojson")]
    if not files:
        errs.append("no json files in " + str(root))
    for p in files:
        try:
            json.loads(p.read_text(encoding="utf-8"), parse_constant=reject)
        except Exception as e:
            errs.append(f"{p.name}: {e}")
    for name in REQUIRED:
        p = root / name
        if not p.exists():
            errs.append("missing " + name)
        elif p.stat().st_size < 50:
            errs.append(name + " is almost empty")
    sp = root / "stations.json"
    if sp.exists():
        try:
            d = json.loads(sp.read_text(encoding="utf-8"))
            st = d.get("stations", d) if isinstance(d, dict) else d
            if len(st) < MIN_STATIONS:
                errs.append(f"only {len(st)} stations (need {MIN_STATIONS})")
            else:
                print(f"stations: {len(st)}")
        except Exception:
            pass
    if errs:
        print("VALIDATION FAILED")
        for e in errs:
            print(" -", e)
        sys.exit(1)
    print(f"ok: {len(files)} files")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "public/api/v1")
