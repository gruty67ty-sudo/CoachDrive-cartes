#!/usr/bin/env python3
"""
CoachDrive – préparation des cartes hors ligne.

Lit les extraits OpenStreetMap filtrés (routes + panneaux) et produit :
  - un paquet par département : dep_XX.bin (toutes les tuiles de son emprise)
  - manifest.json (liste des paquets, date, emprises)

Le format des tuiles est exactement celui lu par l'appli (Tiles.read, format 3) :
chaque nœud porte son altitude (décimètres), tirée du modèle de relief Copernicus GLO-30.
Données © contributeurs OpenStreetMap, licence ODbL.
Relief : Copernicus DEM GLO-30 © DLR e.V. 2010-2014 et © Airbus Defence and Space GmbH 2014-2018,
fourni dans le cadre du programme Copernicus.

Usage : build_maps.py <dossier_travail> <dossier_sortie>
  dossier_travail doit contenir roads.osm.pbf, bounds.osm.pbf et les *.poly des régions.
"""
import glob
import gzip
import json
import math
import os
import re
import struct
import sys
import time
import urllib.error
import urllib.request

import numpy as np
import osmium

TILE = 0.05
FORMAT = 3
NO_ELE = -32768  # altitude inconnue
DEM_URL = "https://copernicus-dem-30m.s3.amazonaws.com/{n}/{n}.tif"
ROADS = {
    "motorway", "motorway_link", "trunk", "trunk_link", "primary", "primary_link",
    "secondary", "secondary_link", "tertiary", "tertiary_link", "unclassified",
    "residential", "living_street",
}
# Départements à construire (mode --fr) : rempli depuis la ligne de commande
DEPS = {}
# Pays des routes en cours (mode --zone) : limitations implicites
COUNTRY = "fr"

# Limitations implicites par pays (valeurs « XX:urban », « XX:rural »… et autoroute sans panneau)
IMPLICIT = {
    "fr": {"urban": 50, "rural": 80, "motorway": 130, "trunk": 110, "living_street": 20, "walk": 20},
    "be": {"urban": 50, "rural": 90, "motorway": 120, "trunk": 120, "living_street": 20, "walk": 20},
    "be-vlg": {"urban": 50, "rural": 70, "motorway": 120, "trunk": 120, "living_street": 20},
    "be-wal": {"urban": 50, "rural": 90, "motorway": 120, "trunk": 120, "living_street": 20},
    "be-bru": {"urban": 30, "rural": 70, "motorway": 120, "trunk": 120, "living_street": 20},
    "lu": {"urban": 50, "rural": 90, "motorway": 130, "trunk": 90, "living_street": 20},
    "ch": {"urban": 50, "rural": 80, "motorway": 120, "trunk": 100, "living_street": 20},
    "de": {"urban": 50, "rural": 100, "motorway": 999, "trunk": 100, "living_street": 7, "walk": 7, "bicycle_road": 30},
    "it": {"urban": 50, "rural": 90, "motorway": 130, "trunk": 110, "living_street": 10},
    "es": {"urban": 50, "rural": 90, "motorway": 120, "trunk": 100, "living_street": 20},
    "mc": {"urban": 50, "rural": 50, "motorway": 50, "trunk": 50, "living_street": 20},
    "ad": {"urban": 50, "rural": 90, "motorway": 90, "trunk": 90, "living_street": 20},
}


# ---------------------------------------------------------------- utilitaires (copie fidèle de l'appli)

def speed(v):
    if not v:
        return 0
    s = v.strip().lower()
    if s in ("none", "signals"):
        return 999
    if s == "walk":
        return 10
    # « FR:urban », « DE:rural », « BE-VLG:rural », « CH:motorway »…
    m = re.match(r"^([a-z]{2}(?:-[a-z]{2,3})?):([a-z_]+)$", s)
    if m:
        tab = IMPLICIT.get(m.group(1)) or IMPLICIT.get(m.group(1)[:2]) or {}
        if m.group(2) in tab:
            return tab[m.group(2)]
    m = re.search(r"[a-z]{2}(?:-[a-z]{2,3})?:zone\s*:?(\d+)", s)
    if m:
        return int(m.group(1))
    m = re.search(r"[a-z]{2}(?:-[a-z]{2,3})?:(\d+)", s)
    if m:
        return int(m.group(1))
    m = re.match(r"^(\d+)", s)
    if not m:
        return 0
    n = int(m.group(1))
    return int(n * 1.609) if "mph" in s else n


def tx(lon):
    return math.floor(lon / TILE)


def ty(lat):
    return math.floor(lat / TILE)


def key(x, y):
    k = (x << 32) | (y & 0xFFFFFFFF)
    if k >= 2 ** 63:
        k -= 2 ** 64
    return k


def java_utf(s):
    """Encodage « UTF-8 modifié » de DataOutputStream.writeUTF."""
    out = bytearray()

    def enc3(c):
        return bytes([0xE0 | (c >> 12), 0x80 | ((c >> 6) & 0x3F), 0x80 | (c & 0x3F)])

    for ch in s:
        c = ord(ch)
        if c > 0xFFFF:
            c -= 0x10000
            out += enc3(0xD800 + (c >> 10))
            out += enc3(0xDC00 + (c & 0x3FF))
        elif 0 < c < 0x80:
            out.append(c)
        elif c < 0x800:
            out += bytes([0xC0 | (c >> 6), 0x80 | (c & 0x3F)])
        else:
            out += enc3(c)
    out = bytes(out[:65000])
    return struct.pack(">H", len(out)) + out


# ---------------------------------------------------------------- lecture OSM

class RoadHandler(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.ways = []   # (id, cls, name, fwd, bwd, oneway, roundabout, [(nodeid, lat, lon)])
        self.feats = {}  # nodeid -> (type, dir)

    def node(self, n):
        t = n.tags
        hw = t.get("highway")
        ts = t.get("traffic_sign") or ""
        typ = 0
        if hw == "traffic_signals":
            typ = 1
        elif hw == "stop":
            typ = 2
        elif hw == "give_way":
            typ = 3
        elif hw == "mini_roundabout":
            typ = 4
        elif "FR:AB1" in ts:
            typ = 5
        else:
            # Ralentisseurs : 6 dos-d'âne, 7 plateau, 8 coussin berlinois, 9 chicane, 10 autre
            tc = t.get("traffic_calming") or ""
            if tc in ("bump", "hump", "mini_bumps", "speed_bump", "speed_hump"):
                typ = 6
            elif tc == "table":
                typ = 7
            elif tc == "cushion":
                typ = 8
            elif tc == "chicane":
                typ = 9
            elif tc and tc not in ("no", "rumble_strip", "island", "choker", "painted_table"):
                typ = 10
        if typ:
            d = t.get("direction") or t.get("traffic_signals:direction")
            self.feats[n.id] = (typ, 1 if d == "forward" else -1 if d == "backward" else 0)

    def way(self, w):
        t = w.tags
        hw = t.get("highway")
        if hw not in ROADS or len(w.nodes) < 2:
            return
        try:
            pts = [(nd.ref, nd.lat, nd.lon) for nd in w.nodes]
        except osmium.InvalidLocationError:
            return
        base = hw[:-5] if hw.endswith("_link") else hw
        cls = {"motorway": 1, "trunk": 2, "primary": 3, "secondary": 4,
               "tertiary": 5, "unclassified": 6, "residential": 7}.get(base, 8)
        junction = t.get("junction")
        roundabout = junction in ("roundabout", "circular")
        ow_tag = t.get("oneway")
        if ow_tag in ("yes", "1", "true"):
            ow = 1
        elif ow_tag in ("-1", "reverse"):
            ow = -1
        elif ow_tag in ("no", "false", "0"):
            ow = 0
        else:
            ow = 1 if (roundabout or base == "motorway") else 0
        generic = (speed(t.get("maxspeed")) or speed(t.get("maxspeed:type")) or speed(t.get("source:maxspeed"))
                   or speed(t.get("zone:maxspeed"))
                   or (IMPLICIT[COUNTRY]["motorway"] if hw == "motorway"
                       else IMPLICIT[COUNTRY]["living_street"] if hw == "living_street" else 0))
        fwd = speed(t.get("maxspeed:forward")) or generic
        bwd = speed(t.get("maxspeed:backward")) or generic
        ref = t.get("ref")
        nm = t.get("name")
        if ref:
            name = f"{nm}|{ref}" if nm else ref
        else:
            name = nm or ""
        self.ways.append((w.id, cls, name, fwd, bwd, ow, roundabout, pts))


class BoundaryRelations(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.members = {}  # code -> set(way ids)

    def relation(self, r):
        t = r.tags
        if t.get("boundary") == "administrative" and t.get("admin_level") == "6":
            code = t.get("ref:INSEE")
            if code in DEPS:
                self.members.setdefault(code, set()).update(m.ref for m in r.members if m.type == "w")


class BoundaryWays(osmium.SimpleHandler):
    def __init__(self, way_to_codes):
        super().__init__()
        self.way_to_codes = way_to_codes
        self.bbox = {}  # code -> [s, w, n, e]

    def way(self, w):
        codes = self.way_to_codes.get(w.id)
        if not codes:
            return
        for nd in w.nodes:
            try:
                la, lo = nd.lat, nd.lon
            except osmium.InvalidLocationError:
                continue
            for c in codes:
                b = self.bbox.setdefault(c, [90.0, 180.0, -90.0, -180.0])
                b[0] = min(b[0], la); b[1] = min(b[1], lo)
                b[2] = max(b[2], la); b[3] = max(b[3], lo)


def read_polys(work):
    """Contours des extraits Geofabrik (pour repérer les tuiles incomplètes en bordure)."""
    polys = []
    for f in glob.glob(os.path.join(work, "*.poly")):
        with open(f) as fh:
            lines = [l.strip() for l in fh if l.strip()]
        i = 1
        while i < len(lines) and lines[i] != "END":
            section = lines[i]
            i += 1
            ring = []
            while lines[i] != "END":
                p = lines[i].split()
                ring.append((float(p[0]), float(p[1])))
                i += 1
            i += 1
            if not section.startswith("!"):
                polys.append(ring)
    return polys


def inside(lon, lat, polys):
    for ring in polys:
        c = False
        n = len(ring)
        j = n - 1
        for i in range(n):
            xi, yi = ring[i]
            xj, yj = ring[j]
            if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi + 1e-15) + xi:
                c = not c
            j = i
        if c:
            return True
    return False


# ---------------------------------------------------------------- relief (altitude des routes)

def dem_name(lat0, lon0):
    ns = "N" if lat0 >= 0 else "S"
    ew = "E" if lon0 >= 0 else "W"
    return f"Copernicus_DSM_COG_10_{ns}{abs(lat0):02d}_00_{ew}{abs(lon0):03d}_00_DEM"


def dem_download(lat0, lon0, folder):
    """Télécharge une dalle de 1° × 1° ; None si elle n'existe pas (pleine mer)."""
    n = dem_name(lat0, lon0)
    f = os.path.join(folder, n + ".tif")
    if os.path.exists(f):
        return f
    for attempt in range(3):
        try:
            with urllib.request.urlopen(DEM_URL.format(n=n), timeout=120) as r, open(f + ".part", "wb") as o:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    o.write(chunk)
            os.replace(f + ".part", f)
            return f
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                return None
            time.sleep(5)
        except Exception:
            time.sleep(5)
    print(f"  ! dalle de relief {n} indisponible", flush=True)
    return None


def dem_load(path):
    """Renvoie (tableau d'altitudes, x0, dx, y0, dy) ; x = longitude, y = latitude du coin haut-gauche."""
    import rasterio
    with rasterio.open(path) as ds:
        arr = ds.read(1).astype(np.float32)
        nod = ds.nodata
        t = ds.transform
    if nod is not None:
        arr[arr == nod] = np.nan
    arr[arr < -100] = np.nan
    return arr, t.c, t.a, t.f, t.e


def dem_sample(arr, x0, dx, y0, dy, lats, lons):
    """
    Altitude au sol sous chaque point. Le modèle Copernicus est un modèle de surface :
    arbres et bâtiments le rehaussent. On prend le 30e centile d'une fenêtre 3 × 3
    (environ 90 m) pour se rapprocher de la chaussée.
    """
    h, w = arr.shape
    col = np.floor((lons - x0) / dx).astype(np.int64)
    row = np.floor((lats - y0) / dy).astype(np.int64)
    vals = []
    for dr in (-1, 0, 1):
        for dc in (-1, 0, 1):
            r = np.clip(row + dr, 0, h - 1)
            c = np.clip(col + dc, 0, w - 1)
            vals.append(arr[r, c])
    stack = np.stack(vals, axis=1)
    with np.errstate(all="ignore"):
        out = np.nanpercentile(stack, 30, axis=1)
    return out


def _line_at(dd, ee, x):
    """Valeur en x d'une droite ajustée aux points (dd, ee)."""
    if len(dd) < 2 or np.ptp(dd) < 1.0:
        return float(np.mean(ee))
    m = dd.mean()
    k = float(np.sum((dd - m) * (ee - ee.mean())) / np.sum((dd - m) ** 2))
    return float(ee.mean() + k * (x - m))


def smooth_way(ele, lats, lons):
    """
    Lissage le long de la route : droite ajustée localement (±60 m), en écartant les points
    nettement au-dessus (arbres, bâtiments), puis pente bornée à 15 %. Une droite locale
    reste juste aux extrémités du tronçon, là où une moyenne aplatirait la pente.
    """
    n = len(ele)
    if n < 2:
        return ele
    kx = math.cos(math.radians(float(lats[0]))) * 111320.0
    d = np.concatenate([[0.0], np.cumsum(np.hypot(np.diff(lons) * kx, np.diff(lats) * 110574.0))])
    known = ~np.isnan(ele)
    if not known.any():
        return ele
    if not known.all():
        ele = np.interp(d, d[known], ele[known])
    out = np.empty(n)
    for i in range(n):
        lo = np.searchsorted(d, d[i] - 60.0)
        hi = np.searchsorted(d, d[i] + 60.0, side="right")
        dd = d[lo:hi]; ee = ele[lo:hi]
        if len(dd) >= 3 and np.ptp(dd) >= 1.0:
            m = dd.mean()
            k = float(np.sum((dd - m) * (ee - ee.mean())) / np.sum((dd - m) ** 2))
            res = ee - (ee.mean() + k * (dd - m))
            keep = res < 3.0
            if keep.sum() >= 2:
                dd = dd[keep]; ee = ee[keep]
        out[i] = _line_at(dd, ee, d[i])
    for i in range(1, n):
        step = d[i] - d[i - 1]
        if step > 0:
            out[i] = min(max(out[i], out[i - 1] - 0.15 * step), out[i - 1] + 0.15 * step)
    return out


DENSE_STEP = 20.0   # échantillonnage du relief le long des routes (m)
KEEP_DEV = 1.0      # écart d'altitude (m) au-delà duquel un point intermédiaire est gardé


def _simplify(d, e, i0, i1, keep):
    """Douglas-Peucker sur le profil (distance, altitude) entre i0 et i1."""
    if i1 - i0 < 2:
        return
    span = d[i1] - d[i0]
    if span <= 0:
        return
    seg = e[i0] + (e[i1] - e[i0]) * (d[i0 + 1:i1] - d[i0]) / span
    dev = np.abs(e[i0 + 1:i1] - seg)
    j = int(np.argmax(dev))
    if dev[j] > KEEP_DEV:
        m = i0 + 1 + j
        keep[m] = True
        _simplify(d, e, i0, m, keep)
        _simplify(d, e, m, i1, keep)


def add_elevations(ways, work, loader=None):
    """
    Ajoute à chaque tronçon l'altitude de ses nœuds (décimètres, int16).
    Les routes droites ont peu de nœuds : une bosse entre deux nœuds éloignés serait invisible.
    On échantillonne donc le relief tous les 20 m, puis on ne garde que les points intermédiaires
    utiles (ceux qui changent vraiment le profil), ajoutés comme nœuds « virtuels » (identifiant négatif).
    """
    folder = os.path.join(work, "dem")
    os.makedirs(folder, exist_ok=True)
    # 1) Points denses : nœuds d'origine + points tous les 20 m sur les segments longs
    dense = []   # par tronçon : (lats, lons, orig_index ou -1)
    total = 0
    for w in ways:
        pts = w[7]
        la_l = []; lo_l = []; og = []
        for i, (_, la, lo) in enumerate(pts):
            if i > 0:
                pla, plo = pts[i - 1][1], pts[i - 1][2]
                kx = math.cos(math.radians(la)) * 111320.0
                L = math.hypot((lo - plo) * kx, (la - pla) * 110574.0)
                n = int(L // DENSE_STEP)
                for k in range(1, n):
                    f = k / n
                    la_l.append(pla + (la - pla) * f); lo_l.append(plo + (lo - plo) * f); og.append(-1)
            la_l.append(la); lo_l.append(lo); og.append(i)
        dense.append((np.array(la_l), np.array(lo_l), np.array(og)))
        total += len(la_l)
    lats = np.concatenate([x[0] for x in dense]) if dense else np.empty(0)
    lons = np.concatenate([x[1] for x in dense]) if dense else np.empty(0)
    print(f"  {total} points de relief à échantillonner", flush=True)

    # 2) Échantillonnage du relief, dalle par dalle
    ele = np.full(total, np.nan)
    keys = np.floor(lats).astype(np.int64) * 1000 + (np.floor(lons).astype(np.int64) + 500)
    order = np.argsort(keys, kind="stable")
    sk = keys[order]
    bounds = np.flatnonzero(np.diff(sk)) + 1
    for g in np.split(order, bounds):
        if len(g) == 0:
            continue
        lat0 = int(math.floor(lats[g[0]])); lon0 = int(math.floor(lons[g[0]]))
        if loader is None:
            f = dem_download(lat0, lon0, folder)
            if f is None:
                continue
            arr, x0, dx, y0, dy = dem_load(f)
        else:
            got = loader(lat0, lon0)
            if got is None:
                continue
            arr, x0, dx, y0, dy = got
        ele[g] = dem_sample(arr, x0, dx, y0, dy, lats[g], lons[g])
        print(f"  relief {dem_name(lat0, lon0)} : {len(g)} points", flush=True)
        del arr

    # 3) Lissage le long de chaque tronçon, puis simplification
    out = []
    k = 0
    missing = 0
    added = 0
    for w, (la, lo, og) in zip(ways, dense):
        c = len(la)
        e = ele[k:k + c]
        k += c
        if np.isnan(e).all():
            out.append(w + (None,)); missing += 1
            continue
        s = smooth_way(e.copy(), la, lo)
        kx = math.cos(math.radians(float(la[0]))) * 111320.0
        d = np.concatenate([[0.0], np.cumsum(np.hypot(np.diff(lo) * kx, np.diff(la) * 110574.0))])
        keep = og >= 0
        orig_idx = np.flatnonzero(keep)
        for a_, b_ in zip(orig_idx[:-1], orig_idx[1:]):
            _simplify(d, s, int(a_), int(b_), keep)
        pts = w[7]
        new_pts = []
        dm = []
        vcount = 0
        for j in np.flatnonzero(keep):
            if og[j] >= 0:
                new_pts.append(pts[og[j]])
            else:
                vcount += 1
                # Identifiant virtuel unique, négatif (jamais partagé avec un autre tronçon)
                new_pts.append((-(w[0] * 100000 + vcount), float(la[j]), float(lo[j])))
            dm.append(int(np.clip(np.round(s[j] * 10.0), -32000, 32000)))
        added += vcount
        out.append(w[:7] + (new_pts, dm))
    print(f"  altitudes ajoutées ({missing} tronçons sans relief, {added} points intermédiaires gardés)", flush=True)
    return out


# ---------------------------------------------------------------- écriture

def tile_bytes(ways, feats, fetched):
    b = bytearray()
    b += struct.pack(">iq", FORMAT, fetched)
    b += struct.pack(">i", len(ways))
    used = set()
    for (wid, cls, name, fwd, bwd, ow, rb, pts, ele) in ways:
        b += struct.pack(">qb", wid, cls)
        b += java_utf(name[:200])
        b += struct.pack(">hhb?i", fwd, bwd, ow, rb, len(pts))
        for j, (nid, la, lo) in enumerate(pts):
            e = NO_ELE if ele is None else int(ele[j])
            b += struct.pack(">qiih", nid, int(la * 1e7), int(lo * 1e7), e)
            used.add(nid)
    fl = [(nid, feats[nid]) for nid in used if nid in feats]
    b += struct.pack(">i", len(fl))
    for nid, (typ, d) in fl:
        b += struct.pack(">qbb", nid, typ, d)
    return gzip.compress(bytes(b), compresslevel=6)


def main():
    global COUNTRY
    work, out, job_id = sys.argv[1], sys.argv[2], sys.argv[3]
    os.makedirs(out, exist_ok=True)
    now = int(time.time() * 1000)
    job = next(j for j in json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "regions.json")))
               if j["job"] == job_id)
    COUNTRY = job.get("country", "fr")
    if job["mode"] == "fr":
        DEPS.update(job["deps"])

    print("Lecture des routes…", flush=True)
    rh = RoadHandler()
    rh.apply_file(os.path.join(work, "roads.osm.pbf"), locations=True, idx="flex_mem")
    print(f"  {len(rh.ways)} tronçons, {len(rh.feats)} points remarquables", flush=True)

    print("Relief (Copernicus GLO-30)…", flush=True)
    rh.ways = add_elevations(rh.ways, work)

    print("Répartition en tuiles…", flush=True)
    tiles = {}
    for wi, w in enumerate(rh.ways):
        pts = w[7]
        ks = set()
        for a, c in zip(pts, pts[1:]):
            la1, lo1, la2, lo2 = a[1], a[2], c[1], c[2]
            n = max(1, int(math.ceil(max(abs(la2 - la1), abs(lo2 - lo1)) / 0.01)))
            for s in range(n + 1):
                f = s / n
                ks.add(key(tx(lo1 + (lo2 - lo1) * f), ty(la1 + (la2 - la1) * f)))
        for k in ks:
            tiles.setdefault(k, []).append(wi)
    print(f"  {len(tiles)} tuiles avec des routes", flush=True)

    polys = read_polys(work)
    bboxes = {}
    names = {}
    if job["mode"] == "fr":
        print("Emprises des départements…", flush=True)
        br = BoundaryRelations()
        br.apply_file(os.path.join(work, "bounds.osm.pbf"))
        way_to_codes = {}
        for code, ids in br.members.items():
            for i in ids:
                way_to_codes.setdefault(i, []).append(code)
        bw = BoundaryWays(way_to_codes)
        bw.apply_file(os.path.join(work, "bounds.osm.pbf"), locations=True, idx="flex_mem")
        bboxes = bw.bbox
        names = dict(DEPS)
    else:
        # Zone entière : emprise du contour Geofabrik
        pts = [p for ring in polys for p in ring]
        bboxes = {job["code"]: [min(p[1] for p in pts), min(p[0] for p in pts), max(p[1] for p in pts), max(p[0] for p in pts)]}
        names = {job["code"]: job["name"]}
    cache = {}

    def complete(x, y):
        k = (x, y)
        if k not in cache:
            w, s = x * TILE, y * TILE
            cache[k] = all(inside(lo, la, polys) for lo, la in
                           ((w, s), (w + TILE, s), (w, s + TILE), (w + TILE, s + TILE)))
        return cache[k]

    manifest = {"version": 1, "generated": now, "tiles_format": FORMAT,
                "source": "© contributeurs OpenStreetMap (ODbL) ; relief Copernicus DEM GLO-30 (© DLR e.V., © Airbus DS)",
                "deps": {}}
    for code, name in sorted(names.items()):
        b = bboxes.get(code)
        if not b:
            print(f"  ! {code} {name} : emprise introuvable, ignoré", flush=True)
            continue
        fname = f"dep_{code}.bin"
        # Grandes zones peu peuplées (Guyane, Polynésie…) : seules les tuiles avec des routes comptent
        sparse = job["mode"] == "zone" and (b[2] - b[0]) * (b[3] - b[1]) > 4
        count = 0
        with open(os.path.join(out, fname), "wb") as fh:
            entries = []
            for x in range(tx(b[1]), tx(b[3]) + 1):
                for y in range(ty(b[0]), ty(b[2]) + 1):
                    k = key(x, y)
                    if sparse and k not in tiles:
                        continue
                    full = complete(x, y)
                    if k not in tiles and not full:
                        continue  # zone hors couverture sans route : l'appli la récupérera elle-même
                    ways = [rh.ways[i] for i in tiles.get(k, [])]
                    # Tuile en bordure de couverture : date 0, l'appli la complètera en ligne
                    entries.append((k, tile_bytes(ways, rh.feats, now if full else 0)))
            fh.write(b"CDPK" + struct.pack(">ii", 1, len(entries)))
            for k, data in entries:
                fh.write(struct.pack(">qi", k, len(data)))
                fh.write(data)
            count = len(entries)
        size = os.path.getsize(os.path.join(out, fname))
        manifest["deps"][code] = {"name": name, "file": fname, "bytes": size, "tiles": count,
                                  "bbox": [round(v, 5) for v in b], "country": COUNTRY, "date": now}
        print(f"  {code} {name} : {count} tuiles, {size // 1024} Ko", flush=True)

    with open(os.path.join(out, f"part-{job_id}.json"), "w") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=1)
    print("Terminé.", flush=True)


if __name__ == "__main__":
    main()
