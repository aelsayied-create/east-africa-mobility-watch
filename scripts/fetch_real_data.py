"""
Fetch REAL open data for East Africa Mobility Watch (runs in GitHub Actions).

Sources (all public, attribution in README):
  * IDMC Internal Displacement Updates (IDU) API  -> displacement events
  * geoBoundaries gbOpen ADM1                       -> admin-1 boundaries (fetched once)
  * CHIRPS v3.0 Africa monthly rainfall (UCSB CHC)  -> rainfall % of normal
    (CHIRPS v2.0 production ends after December 2026; v3.0 replaces it)

Outputs (committed to data/raw/, then processed by build_data.py):
  idu_igad.csv, igad_adm1.geojson, chirps_window.npz, chirps3_clim_1991_2020.npz

The monthly refresh is all-or-nothing: the IDMC events and the CHIRPS window are
written together only when both downloads succeed, so the site never shows a
12-month window whose displacement and rainfall months disagree. The heavy
CHIRPS climatology (360 files) is cached as soon as it is computed.
"""
import csv
import gzip
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "raw"
IGAD = ["DJI", "ERI", "ETH", "KEN", "SOM", "SSD", "SDN", "UGA"]
# Personal IDMC API key, stored as the GitHub Actions secret IDMC_CLIENT_ID (never in code)
IDU = "https://helix-tools-api.idmcdb.org/external-api/idus/all/?client_id={cid}"
GB = "https://www.geoboundaries.org/api/current/gbOpen/{iso}/ADM1/"
CHIRPS = "https://data.chc.ucsb.edu/products/CHIRPS/v3.0/monthly/africa/tifs/chirps-v3.0.{y}.{m:02d}.tif"
BBOX = (21.0, -5.0, 52.0, 23.5)          # lon_min, lat_min, lon_max, lat_max (IGAD)
BASE = range(1991, 2021)                  # WMO climate normal 1991-2020
GRID = (285, 310)                         # BBOX at 0.1 deg (rows, cols)
CLIM = "chirps3_clim_1991_2020.npz"


def get(url, tries=5):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "eamw-pipeline", "Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req, timeout=120) as r:
                b = r.read()
            return gzip.decompress(b) if b[:2] == b"\x1f\x8b" else b
        except urllib.error.HTTPError as e:
            if e.code == 404 or i == tries - 1:   # a missing file will not appear on retry
                raise
            print("retry", url, e)
        except Exception as e:  # noqa: BLE001
            if i == tries - 1:
                raise
            print("retry", url, e)
        time.sleep(10 * (i + 1))


def window_months(today=None):
    """Last 12 complete months for which CHIRPS is published (it lags ~1 month)."""
    today = today or date.today()
    y, m = today.year, today.month - 1          # previous month
    if m == 0:
        y, m = y - 1, 12
    out = []
    for _ in range(12):
        out.append((y, m))
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return out[::-1]


def hazard_of(r):
    if r["displacement_type"] == "Conflict":
        return "Conflict"
    if r["displacement_type"] == "Disaster":
        return r["type"] if r["type"] in ("Flood", "Drought") else "Other disasters"
    return None


def fetch_idu(months, cid):
    """Return IGAD IDU rows in the window (not written yet)."""
    keep = {f"{y}-{m:02d}" for y, m in months}
    data = json.loads(get(IDU.format(cid=cid)))
    rows = []
    for r in data:
        if r.get("iso3") not in IGAD or r.get("role") != "Recommended figure":
            continue
        d = (r.get("displacement_date") or "")[:10]
        hz = hazard_of(r)
        if d[:7] not in keep or not hz or not r.get("figure"):
            continue
        rows.append({
            "id": r["id"], "event_id": r["event_id"], "iso3": r["iso3"], "date": d, "month": d[:7],
            "hazard": hz, "type": r.get("type") or "", "figure": int(r["figure"]),
            "lat": r.get("latitude"), "lon": r.get("longitude"),
            "locations": r.get("locations_name") or "", "accuracy": r.get("locations_accuracy") or "",
            "source": r.get("sources") or "", "event_name": r.get("event_name") or "",
        })
    rows.sort(key=lambda x: (x["date"], x["id"]))
    if not rows:
        raise RuntimeError("IDU returned no IGAD records in the window")
    print(f"IDU: {len(rows)} IGAD records in window")
    return rows


def write_idu(rows):
    with (RAW / "idu_igad.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


def fetch_adm1():
    """Boundaries are reference data: fetched once, then kept (geoBoundaries 'current'
    can change without notice, e.g. Ethiopia dropped from 11 to 6 units in Dec 2026)."""
    from shapely.geometry import mapping, shape
    if (RAW / "igad_adm1.geojson").exists():
        print("ADM1: keeping the committed igad_adm1.geojson")
        return
    feats = []
    for iso in IGAD:
        meta = json.loads(get(GB.format(iso=iso)))
        url = meta.get("simplifiedGeometryGeoJSON") or meta["gjDownloadURL"]
        gj = json.loads(get(url))
        for f in gj["features"]:
            p = f["properties"]
            g = shape(f["geometry"]).simplify(0.01, preserve_topology=True)
            feats.append({"type": "Feature",
                          "properties": {"id": p.get("shapeID") or f"{iso}-{len(feats)}", "iso3": iso,
                                         "name": p.get("shapeName", "?")},
                          "geometry": mapping(g)})
        print("ADM1", iso, len(gj["features"]))
    (RAW / "igad_adm1.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": feats}))


def chirps_grid(y, m):
    """Read one CHIRPS month, crop to BBOX, aggregate 0.05 deg -> 0.1 deg (mean)."""
    import rasterio
    from rasterio.windows import from_bounds
    url = CHIRPS.format(y=y, m=m)
    try:
        raw = get(url)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        raw = get(url + ".gz")
    with rasterio.MemoryFile(raw) as mem, mem.open() as ds:
        b = ds.bounds
        if not (b.left <= BBOX[0] and b.bottom <= BBOX[1] and b.right >= BBOX[2] and b.top >= BBOX[3]):
            raise RuntimeError(f"CHIRPS {y}-{m:02d} extent {tuple(b)} does not cover {BBOX}")
        win = from_bounds(*BBOX, ds.transform).round_offsets().round_lengths()
        a = ds.read(1, window=win).astype("float32")
        nodata = ds.nodata
    a = a[:GRID[0] * 2, :GRID[1] * 2]
    if a.shape != (GRID[0] * 2, GRID[1] * 2):
        raise RuntimeError(f"CHIRPS {y}-{m:02d}: unexpected crop {a.shape}")
    a[a < 0] = np.nan
    if nodata is not None:
        a[a == nodata] = np.nan
    a = a.reshape(GRID[0], 2, GRID[1], 2)
    return np.nanmean(a, axis=(1, 3))


def chirps_climatology():
    """1991-2020 monthly normal from CHIRPS v3 (computed once, cached in data/raw)."""
    clim_path = RAW / CLIM
    if clim_path.exists():
        return np.load(clim_path)["clim"]
    jobs = [(y, m) for m in range(1, 13) for y in BASE]
    with ThreadPoolExecutor(8) as ex:
        grids = list(ex.map(lambda ym: chirps_grid(*ym), jobs))
    clim = np.stack([np.nanmean(np.stack(grids[i * len(BASE):(i + 1) * len(BASE)]), axis=0)
                     for i in range(12)]).astype("float32")
    np.savez_compressed(clim_path, clim=clim, bbox=np.array(BBOX))
    print("CHIRPS v3 climatology", clim.shape)
    return clim


def fetch_chirps_window(months, clim):
    with ThreadPoolExecutor(6) as ex:
        obs = np.stack(list(ex.map(lambda ym: chirps_grid(*ym), months)))
    print("CHIRPS window", obs.shape)
    return obs


def write_chirps_window(months, obs, clim):
    np.savez_compressed(RAW / "chirps_window.npz", obs=obs.astype("float32"),
                        clim=np.stack([clim[m - 1] for _, m in months]).astype("float32"),
                        months=np.array([f"{y}-{m:02d}" for y, m in months]), bbox=np.array(BBOX))


def main():
    RAW.mkdir(parents=True, exist_ok=True)
    win = window_months()
    print("Window:", win[0], "->", win[-1])
    fetch_adm1()
    clim = chirps_climatology()          # cached even if a later step fails
    cid = os.environ.get("IDMC_CLIENT_ID", "").strip()
    if not cid:
        sys.exit("IDMC_CLIENT_ID secret is not set: add it under Settings > Secrets and variables > "
                 "Actions. Nothing in the published window was changed.")
    rows = fetch_idu(win, cid)
    obs = fetch_chirps_window(win, clim)
    # both downloads succeeded: write the window together
    write_idu(rows)
    write_chirps_window(win, obs, clim)
    (RAW / "SOURCES.json").write_text(json.dumps({
        "fetched": date.today().isoformat(),
        "window": [f"{y}-{m:02d}" for y, m in win],
        "idu": IDU.split("?")[0], "adm1": "geoBoundaries gbOpen ADM1", "rain": "CHIRPS v3.0 Africa monthly",
    }, indent=1))


if __name__ == "__main__":
    main()
