"""Historique long de la coloration des mélézins par Landsat (depuis 1984).

Même mesure que le suivi Sentinel-2 (`satsuivi`) : jaunissement des pixels de
mélèze par rapport à une image d'été de la même année, moins celui des conifères
persistants voisins. Seules changent la source et la résolution :

- Landsat 5, 7, 8 et 9, réflectance de surface « Collection 2 Level-2 », 30 m ;
- un passage tous les 16 jours par satellite (8 jours quand deux satellites
  volent ensemble), soit 5 à 11 passages par automne, dont la moitié nuageux ;
- images lues sur le Planetary Computer de Microsoft (catalogue STAC public,
  jeton d'accès anonyme), fenêtre de la zone seulement.

Le masque des mélézins est celui d'aujourd'hui : on suppose que les mélézins de
2026 étaient déjà là, ce qui est raisonnable à l'échelle de quelques décennies.

Les mesures vont dans `data/landsat_history.csv`, au format de l'historique
Sentinel-2 (mêmes identifiants de zone), pour être lues par les mêmes fonctions.
"""
from __future__ import annotations

import csv
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import requests

from . import satsuivi
from . import sentinel as s2

STAC = "https://planetarycomputer.microsoft.com/api/stac/v1/search"
SAS = "https://planetarycomputer.microsoft.com/api/sas/v1/token/landsat-c2-l2"
COLLECTION = "landsat-c2-l2"
RES = 30.0
FIRST_YEAR = 1984
MAX_CLOUD = 80.0
# QA_PIXEL : bit 0 remplissage, 1 nuage dilaté, 3 nuage, 4 ombre de nuage, 5 neige
QA_REJECT = (1 << 0) | (1 << 1) | (1 << 3) | (1 << 4) | (1 << 5)
BANDS = {"blue": "blue", "green": "green", "red": "red", "nir08": "nir"}

_token: dict = {"value": None, "expires": 0.0}
_token_lock = threading.Lock()


def sas_token() -> str:
    with _token_lock:
        if _token["value"] is None or time.time() > _token["expires"] - 300:
            r = requests.get(SAS, timeout=60)
            r.raise_for_status()
            d = r.json()
            _token["value"] = d["token"]
            exp = datetime.fromisoformat(d["msft:expiry"].replace("Z", "+00:00")).timestamp()
            _token["expires"] = exp
        return _token["value"]


@dataclass
class Item:
    id: str
    time: str            # ISO 8601, UTC
    cloud: float
    platform: str
    hrefs: dict[str, str]

    @property
    def date(self) -> str:
        return self.time[:10]


def search(lon: float, lat: float, year: int, months: tuple[int, int]) -> list[Item]:
    """Scènes Landsat couvrant le point, pour les mois donnés (début, fin) de l'année."""
    last = 30 if months[1] in (4, 6, 9, 11) else 31
    body = {"collections": [COLLECTION], "intersects": {"type": "Point", "coordinates": [lon, lat]},
            "datetime": f"{year}-{months[0]:02d}-01/{year}-{months[1]:02d}-{last}", "limit": 200}
    for attempt in range(4):
        try:
            r = requests.post(STAC, json=body, timeout=60)
            if r.status_code == 200:
                break
        except requests.RequestException:
            pass
        time.sleep(3 * (attempt + 1))
    else:
        return []
    out = []
    for f in r.json().get("features", []):
        a = f.get("assets", {})
        if not all(k in a for k in (*BANDS, "qa_pixel")):
            continue
        p = f["properties"]
        out.append(Item(f["id"], p["datetime"], float(p.get("eo:cloud_cover", 100)), p.get("platform", ""),
                        {k: a[k]["href"] for k in (*BANDS, "qa_pixel")}))
    return sorted(out, key=lambda i: i.time)


def zone_grid(zone: satsuivi.Zone) -> s2.Grid:
    """Grille fixe de 30 m centrée sur la zone, dans son fuseau UTM."""
    from affine import Affine
    from rasterio.warp import transform as warp_xy
    epsg = 32600 + int((zone.lon + 180) // 6) + 1
    crs = f"EPSG:{epsg}"
    (x,), (y,) = warp_xy("EPSG:4326", crs, [zone.lon], [zone.lat])
    r = max(zone.radius_km, satsuivi.REF_RADIUS_KM) * 1000
    n = int(math.ceil(2 * r / RES))
    x0 = math.floor((x - r) / RES) * RES
    y1 = math.ceil((y + r) / RES) * RES
    return s2.Grid(crs, Affine(RES, 0, x0, 0, -RES, y1), n, n)


def read_item(item: Item, grid: s2.Grid) -> dict[str, np.ndarray]:
    """Réflectances sur la grille de la zone (NaN hors pixels clairs)."""
    import rasterio
    from rasterio.enums import Resampling
    from rasterio.vrt import WarpedVRT
    tok = sas_token()

    def read(key: str) -> np.ndarray:
        with s2._rio_env(), rasterio.open(f"{item.hrefs[key]}?{tok}") as src, WarpedVRT(
                src, crs=grid.crs, transform=grid.transform, width=grid.width, height=grid.height,
                resampling=Resampling.nearest, nodata=0) as vrt:
            return vrt.read(1)

    with ThreadPoolExecutor(5) as ex:
        futs = {k: ex.submit(read, k) for k in (*BANDS, "qa_pixel")}
        raw = {k: f.result() for k, f in futs.items()}
    qa = raw.pop("qa_pixel")
    clear = (qa != 0) & ((qa & QA_REJECT) == 0)
    out = {}
    for k, a in raw.items():
        r = a.astype(np.float32) * 2.75e-5 - 0.2
        r[(a == 0) | ~clear | (r <= 0) | (r > 1)] = np.nan
        out[BANDS[k]] = r
    return out


def zone_masks(zone: satsuivi.Zone, geojsons: list[Path], cache: Path | None) -> tuple[s2.Grid, np.ndarray, np.ndarray]:
    grid = zone_grid(zone)
    win = (0, 0, grid.width, grid.height)
    cpath = cache / f"ls_{zone.id}_{zone.radius_km:g}km.npz" if cache else None
    if cpath and cpath.exists():
        d = np.load(cpath)
        return grid, d["mask"], d["ref"]
    mask = satsuivi._larch_in_window(grid, win, zone, geojsons)
    ref = satsuivi._evergreen_in_window(grid, win, zone) & ~satsuivi._dilate(mask, 2)
    if cpath:
        cpath.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(cpath, mask=mask, ref=ref)
    return grid, mask, ref


def _zone_year(zone: satsuivi.Zone, grid, mask, ref, year: int, tz: str, done: set) -> list[dict]:
    """Mesures d'une zone pour un automne : image d'été de référence, puis chaque passage."""
    items = [i for i in search(zone.lon, zone.lat, year, (7, 11)) if i.cloud <= MAX_CLOUD]
    autumn = [i for i in items if i.date[5:7] in ("09", "10", "11") and (zone.key, i.id) not in done]
    if not autumn:
        return []
    need = mask | ref
    zm = None
    summers = sorted((i for i in items if i.date[5:7] in ("07", "08")), key=lambda i: i.cloud)
    best = None
    for it in summers[:satsuivi.SUMMER_TRIES]:
        try:
            b = read_item(it, grid)
        except Exception:  # noqa: BLE001
            continue
        frac = float(np.isfinite(b["red"][need]).mean()) if need.any() else 0.0
        cand = satsuivi.ZoneMask(zone, "landsat", (0, 0, grid.width, grid.height), grid, mask, ref,
                                 satsuivi._rg(b["red"], b["green"]), satsuivi._ndvi(b["nir"], b["red"]), it.date)
        if frac >= satsuivi.SUMMER_MIN_CLEAR:
            zm = cand
            break
        if best is None or frac > best[0]:
            best = (frac, cand)
    if zm is None and best and best[0] >= 0.6:
        zm = best[1]
    if zm is None:
        return []
    rows = []
    for it in autumn:
        try:
            m = satsuivi.measure(zm, read_item(it, grid))
        except Exception as e:  # noqa: BLE001
            m = {"valid": 0, "reason": f"lecture impossible : {type(e).__name__}", "n_px": 0, "n_ref": 0,
                 "clear_frac": 0}
        when = datetime.fromisoformat(it.time.replace("Z", "+00:00")).astimezone(ZoneInfo(tz))
        rows.append({**{k: "" for k in satsuivi.SAT_FIELDS}, **m,
                     "timestamp": when.replace(tzinfo=None).isoformat(timespec="minutes"),
                     "cam": zone.key, "scene": it.id, "tile": it.platform})
    return rows


def update(zones: list[satsuivi.Zone], years: list[int], geojsons: list[Path], history: Path, tz: str,
           cache: Path | None = None, workers: int = 8, log=print) -> int:
    done = satsuivi.processed(history)
    masks = {}
    for z in zones:
        masks[z.id] = zone_masks(z, geojsons, cache)
        log(f"[{z.id}] {masks[z.id][1].sum() * RES ** 2 / 1e4:.0f} ha de mélèze, "
            f"{masks[z.id][2].sum() * RES ** 2 / 1e4:.0f} ha de témoins (30 m)")
    jobs = [(z, y) for y in years for z in zones if masks[z.id][1].sum() >= satsuivi.MIN_PX]
    history.parent.mkdir(parents=True, exist_ok=True)
    new = not history.exists()
    added = 0
    lock = threading.Lock()

    def run(job):
        z, y = job
        grid, mask, ref = masks[z.id]
        return job, _zone_year(z, grid, mask, ref, y, tz, done)

    with history.open("a", newline="", encoding="utf-8") as f, ThreadPoolExecutor(workers) as ex:
        w = csv.DictWriter(f, fieldnames=satsuivi.SAT_FIELDS)
        if new:
            w.writeheader()
        for (z, y), rows in ex.map(run, jobs):
            with lock:
                for r in rows:
                    w.writerow(r)
                f.flush()
            added += len(rows)
            ok = sum(1 for r in rows if r["valid"] == 1)
            log(f"  {y} {z.id} : {ok}/{len(rows)} passage(s) exploitable(s)")
    return added
