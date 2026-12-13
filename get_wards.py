#!/usr/bin/env python3
"""Download Nairobi ward boundaries from OpenStreetMap (Overpass) and save them as GeoJSON.
   python get_wards.py [--county DataSets/boundaries/nairobi_county.geojson] [--out DataSets/boundaries/nairobi_wards.geojson] [--level N]

It asks for administrative relations (levels 8-10) inside Nairobi's bounding box, keeps the ones whose centre lies inside
the county, and picks the administrative level that looks like wards (Nairobi has about 85). It prints what it found per
level and saves NOTHING unless one level has 60-110 areas. Use --level to force a level after looking at the printout.
Data (c) OpenStreetMap contributors, ODbL."""
import argparse, json, time, urllib.parse, urllib.request
from pathlib import Path

OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.private.coffee/api/interpreter",
            "https://overpass.kumi.systems/api/interpreter", "https://maps.mail.ru/osm/tools/overpass/api/interpreter"]
BBOX = (-1.46, 36.64, -1.15, 37.12)


def overpass(q):
    last = None
    for rnd in range(3):
        for url in OVERPASS:
            try:
                req = urllib.request.Request(url, data=urllib.parse.urlencode({"data": q}).encode(), headers={"User-Agent": "NaiAir-research/1.0 (naiair@gmail.com)"})
                return json.load(urllib.request.urlopen(req, timeout=180))
            except Exception as e:
                last = e; print(f"  {url.split('/')[2]}: {e}")
        time.sleep(20 * (rnd + 1))                      # servers are shared; wait and try the list again
    raise SystemExit(f"Overpass failed on every server: {last}. Try again in a few minutes.")


def stitch(ways):
    """Join way geometries (lists of (lon, lat)) that share end points into closed rings."""
    segs = [list(w) for w in ways if len(w) > 1]; rings = []
    while segs:
        ring = segs.pop(0)
        while ring[0] != ring[-1]:
            for i, s in enumerate(segs):
                if s[0] == ring[-1]: ring += s[1:]
                elif s[-1] == ring[-1]: ring += s[::-1][1:]
                elif s[-1] == ring[0]: ring = s[:-1] + ring
                elif s[0] == ring[0]: ring = s[::-1][:-1] + ring
                else: continue
                segs.pop(i); break
            else:
                break                                   # cannot close: drop this ring
        if ring[0] == ring[-1] and len(ring) >= 4: rings.append(ring)
    return rings


def pir(x, y, ring):
    ins = False; j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]; xj, yj = ring[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi + 1e-300) + xi: ins = not ins
        j = i
    return ins


def relation_geometry(rel):
    outer = stitch([[(p["lon"], p["lat"]) for p in m["geometry"]] for m in rel.get("members", []) if m["type"] == "way" and m.get("role") in ("outer", "") and m.get("geometry")])
    inner = stitch([[(p["lon"], p["lat"]) for p in m["geometry"]] for m in rel.get("members", []) if m["type"] == "way" and m.get("role") == "inner" and m.get("geometry")])
    if not outer: return None
    polys = [[o] for o in outer]
    for h in inner:
        for p in polys:
            if pir(h[0][0], h[0][1], p[0]): p.append(h); break
    return {"type": "Polygon", "coordinates": [[list(c) for c in r] for r in polys[0]]} if len(polys) == 1 else \
           {"type": "MultiPolygon", "coordinates": [[[list(c) for c in r] for r in p] for p in polys]}


def centre(geom):
    pts = [p for poly in ([geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"]) for p in poly[0]]
    return sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--county", default="DataSets/boundaries/nairobi_county.geojson"); ap.add_argument("--out", default="DataSets/boundaries/nairobi_wards.geojson")
    ap.add_argument("--level", type=int)
    a = ap.parse_args()
    county = None
    if Path(a.county).exists():
        cj = json.loads(Path(a.county).read_text(encoding="utf-8")); g = cj["features"][0]["geometry"] if cj.get("type") == "FeatureCollection" else cj
        county = g["coordinates"][0] if g["type"] == "Polygon" else [p[0] for p in g["coordinates"]][0]
    s, w, n, e = BBOX
    box = f"({s},{w},{n},{e})"
    tags = overpass(f'[out:json][timeout:120];relation["boundary"="administrative"]["admin_level"~"^(8|9|10)$"]{box};out tags;')
    cnt = {}
    for r in tags.get("elements", []): cnt[int(r["tags"].get("admin_level", 0))] = cnt.get(int(r["tags"].get("admin_level", 0)), 0) + 1
    print("areas in the bounding box per admin_level (before filtering to the county):", dict(sorted(cnt.items())))
    want = a.level or next((l for l in sorted(cnt) if 60 <= cnt[l] <= 160), None)
    if want is None: raise SystemExit("No administrative level in this area has 60-160 areas, so I am not saving anything. The wards may not be mapped in OpenStreetMap.")
    print("fetching shapes for admin_level", want)
    data = overpass(f'[out:json][timeout:170];relation["boundary"="administrative"]["admin_level"="{want}"]{box};out geom;')
    by = {}
    for rel in data.get("elements", []):
        geom = relation_geometry(rel)
        if not geom: continue
        cx, cy = centre(geom)
        if county and not pir(cx, cy, county): continue
        lvl = int(rel["tags"].get("admin_level", 0)); by.setdefault(lvl, []).append((rel["tags"].get("name", f"relation {rel['id']}"), geom))
    for lvl in sorted(by): print(f"admin_level {lvl}: {len(by[lvl])} areas inside the county, e.g. {', '.join(x[0] for x in by[lvl][:4])}")
    lvl = a.level or next((l for l in sorted(by) if 60 <= len(by[l]) <= 110), None)
    if lvl is None or lvl not in by:
        raise SystemExit("No level has 60-110 areas, so I am not saving anything. Look at the list above; if one level looks right, rerun with --level N.")
    feats = [{"type": "Feature", "properties": {"NAME": nm.replace(" Ward", "").strip()}, "geometry": g} for nm, g in by[lvl]]
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps({"type": "FeatureCollection", "features": feats}), encoding="utf-8")
    print(f"saved {a.out}: {len(feats)} wards from admin_level {lvl}")


if __name__ == "__main__":
    main()
