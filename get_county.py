#!/usr/bin/env python3
"""Download the Nairobi County outline from OpenStreetMap (Nominatim) and save it as GeoJSON.
   python get_county.py [out.geojson]      default: DataSets/boundaries/nairobi_county.geojson
One request, as Nominatim's usage policy asks. Data (c) OpenStreetMap contributors, ODbL."""
import json, sys, urllib.parse, urllib.request
from pathlib import Path

out = Path(sys.argv[1] if len(sys.argv) > 1 else "DataSets/boundaries/nairobi_county.geojson")
url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(
    {"q": "Nairobi County, Kenya", "format": "geojson", "polygon_geojson": 1, "limit": 5})
req = urllib.request.Request(url, headers={"User-Agent": "NaiAir-research/1.0 (naiair@gmail.com)"})
data = json.load(urllib.request.urlopen(req, timeout=60))


def pts(g):
    polys = [g["coordinates"]] if g["type"] == "Polygon" else g["coordinates"] if g["type"] == "MultiPolygon" else []
    return [p for poly in polys for p in poly[0]]


best = None
for f in data.get("features", []):
    p = f["properties"]; g = f["geometry"]; ps = pts(g)
    print("candidate:", p.get("display_name"), "|", p.get("category"), p.get("type"), "|", g["type"], len(ps), "vertices")
    if not ps: continue
    w, e = min(x for x, _ in ps), max(x for x, _ in ps); s, n = min(y for _, y in ps), max(y for _, y in ps)
    # Nairobi County is roughly lon 36.65-37.10, lat -1.45 to -1.16 (about 700 km2)
    if 36.5 <= w and e <= 37.3 and -1.6 <= s and n <= -1.0 and (e - w) > 0.2 and best is None:
        best = (f, (w, s, e, n))
if not best:
    raise SystemExit("No polygon with Nairobi's expected extent was returned. Nothing saved.")
f, (w, s, e, n) = best
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps({"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {"name": "Nairobi County", "source": "OpenStreetMap contributors (ODbL)"},
                                                                       "geometry": f["geometry"]}]}), encoding="utf-8")
print(f"saved {out}  bbox lon {w:.3f}..{e:.3f}, lat {s:.3f}..{n:.3f}  ({len(pts(f['geometry']))} vertices)")
