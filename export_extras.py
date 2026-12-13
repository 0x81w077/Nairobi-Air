#!/usr/bin/env python3
"""
NaiAir extras exporter: places (schools, health facilities) and ward averages. Needs only the standard library.

  python export_extras.py --api public/api/v1 --places [--county nairobi_county.geojson]
  python export_extras.py --api public/api/v1 --wards DataSets/boundaries/nairobi_wards.geojson --ward-name-field NAME
  (both can be given together; run it after export_map_data.py, it reads stations.json / grid.json / grid_tomorrow.json)

Writes into --api:
  places.json   every place with the estimated AQI at its location (inverse-distance weighting from online stations,
                max 6 km, same rule as the map surface) and how far the nearest station is
  wards.geojson your ward polygons with properties: name, aqi, category, basis ("stations" or "estimated"),
                stations_inside, forecast_aqi (from grid_tomorrow, when it exists), nearest_km

Nothing is invented: a place or ward with no online station within 6 km gets aqi = null.
"""
import argparse, json, math, re, time, urllib.parse, urllib.request
from pathlib import Path

CATS = [(50, "Good"), (100, "Moderate"), (150, "Unhealthy for Sensitive Groups"), (200, "Unhealthy"), (300, "Very Unhealthy"), (10**9, "Hazardous")]
BBOX = (-1.45, 36.65, -1.15, 37.05)      # S, W, N, E for Overpass
OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter"]


def cat(a):
    return None if a is None else next(n for hi, n in CATS if a <= hi)


def km(la1, lo1, la2, lo2):
    r = 6371.0
    p1, p2 = math.radians(la1), math.radians(la2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lo2 - lo1) / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def idw(points, la, lo, power=2.0, max_km=6.0):
    """points = [(lat, lon, value)]. Returns (estimate, nearest_km, confidence) or (None, nearest_km, 0)."""
    num = den = 0.0; nearest = None
    for pla, plo, v in points:
        d = km(la, lo, pla, plo)
        nearest = d if nearest is None else min(nearest, d)
        if d <= max_km:
            if d < 0.05: return float(v), d, 1.0
            w = 1.0 / d ** power; num += w * v; den += w
    if den == 0: return None, nearest, 0.0
    return num / den, nearest, max(0.0, 1 - nearest / max_km)


def point_in_ring(x, y, ring):
    inside = False; n = len(ring); j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]; xj, yj = ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi + 1e-300) + xi:
            inside = not inside
        j = i
    return inside


def polys(geom):
    if geom["type"] == "Polygon": return [geom["coordinates"]]
    if geom["type"] == "MultiPolygon": return geom["coordinates"]
    return []


def in_geom(x, y, geom):
    for poly in polys(geom):
        if point_in_ring(x, y, poly[0]) and not any(point_in_ring(x, y, h) for h in poly[1:]):
            return True
    return False


def centroid(geom):
    """Area-weighted centroid of the largest polygon (lon, lat); falls back to the vertex mean."""
    best = None
    for poly in polys(geom):
        ring = poly[0]; a = cx = cy = 0.0
        for i in range(len(ring) - 1):
            x0, y0 = ring[i][:2]; x1, y1 = ring[i + 1][:2]; c = x0 * y1 - x1 * y0
            a += c; cx += (x0 + x1) * c; cy += (y0 + y1) * c
        if abs(a) > 1e-18 and (best is None or abs(a) > best[0]): best = (abs(a), cx / (3 * a), cy / (3 * a))
    if best: return best[1], best[2]
    pts = [p for poly in polys(geom) for p in poly[0]]
    return sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)


def bounds(geom):
    pts = [p for poly in polys(geom) for p in poly[0]]
    return min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts)


def load(api, name):
    f = Path(api) / name
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None


def overpass(query):
    last = None
    for url in OVERPASS:
        for attempt in range(2):
            try:
                req = urllib.request.Request(url, data=urllib.parse.urlencode({"data": query}).encode(), headers={"User-Agent": "NaiAir-research/1.0"})
                return json.load(urllib.request.urlopen(req, timeout=120))
            except Exception as e:
                last = e; time.sleep(5)
    raise SystemExit(f"Overpass failed: {last}")


def export_places(api, mask=None):
    st = load(api, "stations.json")
    pts = [(s["lat"], s["lon"], s["now"]["aqi"]) for s in st["stations"] if s["status"] == "online" and s.get("now") and s["now"].get("aqi") is not None]
    s_, w_, n_, e_ = BBOX; box = f"({s_},{w_},{n_},{e_})"
    q = f"""[out:json][timeout:100];
(
  nwr["amenity"~"^(hospital|clinic)$"]{box};
  nwr["amenity"~"^(school|kindergarten)$"]["name"]{box};
);
out center tags;"""
    cache = Path("DataSets/static/overpass_places.json"); data = json.loads(cache.read_text(encoding="utf-8")) if cache.exists() else overpass(q); cache.parent.mkdir(parents=True, exist_ok=True); cache.write_text(json.dumps(data), encoding="utf-8")
    out, seen = [], set()
    for el in data.get("elements", []):
        t = el.get("tags", {}); la = el.get("lat") or el.get("center", {}).get("lat"); lo = el.get("lon") or el.get("center", {}).get("lon")
        if la is None or lo is None: continue
        if mask and not any(in_geom(lo, la, g) for g in mask): continue
        am = t.get("amenity"); kind = "health" if am in ("hospital", "clinic") else "school"
        name = t.get("name") or ("Unnamed " + am)
        key = (name.lower(), round(la, 4), round(lo, 4))
        if key in seen: continue
        seen.add(key)
        est, nk, conf = idw(pts, la, lo)
        out.append({"id": f"{el['type'][0]}{el['id']}", "name": name, "kind": kind, "type": am, "lat": round(la, 5), "lon": round(lo, 5),
                    "aqi": None if est is None else round(est), "category": None if est is None else cat(est),
                    "nearest_km": None if nk is None else round(nk, 2), "confidence": round(conf, 2)})
    meta = {k: st.get(k) for k in ("generated_at", "as_of", "newest_reading_at", "data_delay_hours", "delayed", "delay_note")}
    meta["source"] = "OpenStreetMap contributors (ODbL). AQI at each place is an estimate between stations, not a measurement."
    (Path(api) / "places.json").write_text(json.dumps({**meta, "count": len(out), "places": out}, separators=(",", ":")), encoding="utf-8")
    by = {}
    for p in out: by[p["kind"]] = by.get(p["kind"], 0) + 1
    print(f"places.json: {len(out)} places {by}; with an AQI estimate: {sum(1 for p in out if p['aqi'] is not None)}")


def export_wards(api, path, name_field):
    gj = json.loads(Path(path).read_text(encoding="utf-8"))
    feats = gj["features"] if gj.get("type") == "FeatureCollection" else [gj]
    st = load(api, "stations.json"); g = load(api, "grid.json"); gt = load(api, "grid_tomorrow.json")
    on = [s for s in st["stations"] if s["status"] == "online" and s.get("now") and s["now"].get("aqi") is not None]
    pts = [(s["lat"], s["lon"], s["now"]["aqi"]) for s in on]
    cells = g["cells"] if g else []; cells_t = gt["cells"] if gt else []
    out = []
    for i, f in enumerate(feats):
        geom = f["geometry"]; props = f.get("properties") or {}
        name = props.get(name_field) or props.get("name") or props.get("NAME") or f"Ward {i + 1}"
        name = re.sub(r"\s+ward$", "", str(name).strip(), flags=re.I)
        x0, y0, x1, y1 = bounds(geom)
        inside = [s for s in on if x0 <= s["lon"] <= x1 and y0 <= s["lat"] <= y1 and in_geom(s["lon"], s["lat"], geom)]
        cx, cy = centroid(geom)
        est, nk, conf = idw(pts, cy, cx)
        if inside:
            aqi, basis = sum(s["now"]["aqi"] for s in inside) / len(inside), "stations"
        else:
            cin = [c["aqi"] for c in cells if x0 <= c["lon"] <= x1 and y0 <= c["lat"] <= y1 and in_geom(c["lon"], c["lat"], geom)]
            aqi, basis = (sum(cin) / len(cin) if cin else est), "estimated"
        tin = [c["aqi"] for c in cells_t if x0 <= c["lon"] <= x1 and y0 <= c["lat"] <= y1 and in_geom(c["lon"], c["lat"], geom)]
        rounded = lambda ring: [[round(p[0], 4), round(p[1], 4)] for p in ring]
        geo = {"type": geom["type"], "coordinates": [[rounded(r) for r in poly] for poly in polys(geom)] if geom["type"] == "MultiPolygon" else [rounded(r) for r in geom["coordinates"]]}
        out.append({"type": "Feature", "geometry": geo, "properties": {
            "name": name, "aqi": None if aqi is None else round(aqi), "category": None if aqi is None else cat(aqi), "basis": basis if aqi is not None else None,
            "stations_inside": len(inside), "nearest_km": None if nk is None else round(nk, 2),
            "forecast_aqi": round(sum(tin) / len(tin)) if tin else None}})
    meta = {k: st.get(k) for k in ("generated_at", "as_of", "newest_reading_at", "data_delay_hours", "delayed", "delay_note")}
    (Path(api) / "wards.geojson").write_text(json.dumps({"type": "FeatureCollection", "meta": meta, "features": out}, separators=(",", ":")), encoding="utf-8")
    withv = [o for o in out if o["properties"]["aqi"] is not None]
    print(f"wards.geojson: {len(out)} wards; with an AQI: {len(withv)} ({sum(1 for o in out if o['properties']['basis'] == 'stations')} from stations inside, "
          f"{sum(1 for o in out if o['properties']['basis'] == 'estimated')} estimated)")
    for o in sorted(withv, key=lambda o: -o["properties"]["aqi"])[:5]: print("  highest:", o["properties"]["name"], o["properties"]["aqi"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="public/api/v1"); ap.add_argument("--places", action="store_true")
    ap.add_argument("--wards", help="GeoJSON of Nairobi ward polygons (WGS84 lon/lat)"); ap.add_argument("--ward-name-field", default="NAME")
    ap.add_argument("--county", help="GeoJSON of the Nairobi county outline; places outside it are dropped (use this if you have no wards file)")
    a = ap.parse_args()
    if not (a.places or a.wards): ap.error("give --places and/or --wards")
    mask = None
    if a.wards:
        gj = json.loads(Path(a.wards).read_text(encoding="utf-8")); mask = [f["geometry"] for f in (gj["features"] if gj.get("type") == "FeatureCollection" else [gj])]
    if a.county:
        cj = json.loads(Path(a.county).read_text(encoding="utf-8")); mask = [f["geometry"] for f in (cj["features"] if cj.get("type") == "FeatureCollection" else [cj])]
    if a.places: export_places(a.api, mask)        # with a wards or county file, only places inside Nairobi are kept
    if a.wards: export_wards(a.api, a.wards, a.ward_name_field)


if __name__ == "__main__":
    main()
