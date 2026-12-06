#!/usr/bin/env python3
"""
CoachDrive – préparation des cartes hors ligne.

Lit les extraits OpenStreetMap filtrés (routes + panneaux) et produit :
  - un paquet par département : dep_XX.bin (toutes les tuiles de son emprise)
  - manifest.json (liste des paquets, date, emprises)

Le format des tuiles est exactement celui lu par l'appli (Tiles.read, format 2).
Données © contributeurs OpenStreetMap, licence ODbL.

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

import osmium

TILE = 0.05
FORMAT = 2
ROADS = {
    "motorway", "motorway_link", "trunk", "trunk_link", "primary", "primary_link",
    "secondary", "secondary_link", "tertiary", "tertiary_link", "unclassified",
    "residential", "living_street",
}
DEPS = {
    "44": "Loire-Atlantique", "49": "Maine-et-Loire", "53": "Mayenne", "72": "Sarthe", "85": "Vendée",
    "22": "Côtes-d'Armor", "29": "Finistère", "35": "Ille-et-Vilaine", "56": "Morbihan",
    "14": "Calvados", "27": "Eure", "50": "Manche", "61": "Orne", "76": "Seine-Maritime",
}


# ---------------------------------------------------------------- utilitaires (copie fidèle de l'appli)

def speed(v):
    if not v:
        return 0
    s = v.strip().lower()
    table = {"none": 999, "signals": 999, "walk": 10, "fr:urban": 50, "fr:rural": 80,
             "fr:motorway": 130, "fr:trunk": 110, "fr:living_street": 20, "fr:walk": 20}
    if s in table:
        return table[s]
    m = re.search(r"fr:zone\s*:?(\d+)", s)
    if m:
        return int(m.group(1))
    m = re.search(r"fr:(\d+)", s)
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
                   or (130 if hw == "motorway" else 20 if hw == "living_street" else 0))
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


# ---------------------------------------------------------------- écriture

def tile_bytes(ways, feats, fetched):
    b = bytearray()
    b += struct.pack(">iq", FORMAT, fetched)
    b += struct.pack(">i", len(ways))
    used = set()
    for (wid, cls, name, fwd, bwd, ow, rb, pts) in ways:
        b += struct.pack(">qb", wid, cls)
        b += java_utf(name[:200])
        b += struct.pack(">hhb?i", fwd, bwd, ow, rb, len(pts))
        for (nid, la, lo) in pts:
            b += struct.pack(">qii", nid, int(la * 1e7), int(lo * 1e7))
            used.add(nid)
    fl = [(nid, feats[nid]) for nid in used if nid in feats]
    b += struct.pack(">i", len(fl))
    for nid, (typ, d) in fl:
        b += struct.pack(">qbb", nid, typ, d)
    return gzip.compress(bytes(b), compresslevel=6)


def main():
    work, out = sys.argv[1], sys.argv[2]
    os.makedirs(out, exist_ok=True)
    now = int(time.time() * 1000)

    print("Lecture des routes…", flush=True)
    rh = RoadHandler()
    rh.apply_file(os.path.join(work, "roads.osm.pbf"), locations=True, idx="flex_mem")
    print(f"  {len(rh.ways)} tronçons, {len(rh.feats)} points remarquables", flush=True)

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

    print("Emprises des départements…", flush=True)
    br = BoundaryRelations()
    br.apply_file(os.path.join(work, "bounds.osm.pbf"))
    way_to_codes = {}
    for code, ids in br.members.items():
        for i in ids:
            way_to_codes.setdefault(i, []).append(code)
    bw = BoundaryWays(way_to_codes)
    bw.apply_file(os.path.join(work, "bounds.osm.pbf"), locations=True, idx="flex_mem")

    polys = read_polys(work)
    cache = {}

    def complete(x, y):
        k = (x, y)
        if k not in cache:
            w, s = x * TILE, y * TILE
            cache[k] = all(inside(lo, la, polys) for lo, la in
                           ((w, s), (w + TILE, s), (w, s + TILE), (w + TILE, s + TILE)))
        return cache[k]

    manifest = {"version": 1, "generated": now, "source": "© contributeurs OpenStreetMap (ODbL)", "deps": {}}
    for code, name in sorted(DEPS.items()):
        b = bw.bbox.get(code)
        if not b:
            print(f"  ! {code} {name} : emprise introuvable, ignoré", flush=True)
            continue
        fname = f"dep_{code}.bin"
        count = 0
        with open(os.path.join(out, fname), "wb") as fh:
            entries = []
            for x in range(tx(b[1]), tx(b[3]) + 1):
                for y in range(ty(b[0]), ty(b[2]) + 1):
                    k = key(x, y)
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
                                  "bbox": [round(v, 5) for v in b]}
        print(f"  {code} {name} : {count} tuiles, {size // 1024} Ko", flush=True)

    with open(os.path.join(out, "manifest.json"), "w") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=1)
    print("Terminé.", flush=True)


if __name__ == "__main__":
    main()
