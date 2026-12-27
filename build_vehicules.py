#!/usr/bin/env python3
"""
Base des modèles de voitures pour CoachDrive, à partir des données ouvertes de l'ADEME
(Licence Ouverte / Open Licence 2.0) :
  - « Émissions de CO2 et de polluants des véhicules commercialisés en France » (2006 à 2015)
  - « ADEME - Car Labelling » (véhicules neufs actuels)

Sortie : vehicules.json.gz
  {"v": 2, "source": "...", "generated": <ms>, "rows": [[marque, modèle, version, carburant,
   kW, boîte ("M"/"A"/""), rapports, masse kg, cylindrée cm3, année min, année max, hybride], ...]}
  carburant : essence, diesel, e85, gpl (une hybride garde le carburant de son moteur thermique)
  hybride (v2) : "" (non), "mhev" (légère 48 V), "hev" (non rechargeable), "phev" (rechargeable)
"""
import csv
import gzip
import io
import json
import re
import sys
import time
import unicodedata
import urllib.request
import zipfile

OLD_DATASET = "https://www.data.gouv.fr/api/1/datasets/53ba4c07a3a729219b7bead3/"
CAR_LABELLING = "https://data.ademe.fr/data-fair/api/v1/datasets/ademe-car-labelling/raw"
UA = {"User-Agent": "CoachDrive-vehicules/1.0 (application d'eco-conduite)"}


def get(url, tries=4):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r:
                return r.read()
        except Exception as e:  # réseau capricieux : on réessaie
            print(f"  essai {i + 1} raté pour {url} : {e}")
            time.sleep(5 * (i + 1))
    raise RuntimeError(f"Téléchargement impossible : {url}")


def norm(s):
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


# Noms de colonnes possibles (comparés après normalisation)
COLS = {
    "make": ["lib mrq doss", "lib mrq", "marque", "mrq utac"],
    "model": ["lib mod doss", "modele dossier", "libelle modele", "lib mod", "modele version", "modeles versions", "modele"],
    "version": ["dscom", "designation commerciale", "description commerciale"],
    "fuel": ["energ", "cod cbr", "typ cbr", "carburant", "energie"],
    "kw": ["puiss max", "puissance maximale kw", "puissance maximale", "puissance reelle", "puissance max"],
    "box": ["typ boite nb rapp", "boite de vitesse", "type de boite", "bv"],
    "gears": ["nombre rapports"],
    "mass": ["masse ordma min", "masse vide euro min kg", "poids a vide", "masse om min"],
    "displ": ["cylindree"],
    # Car Labelling : colonnes propres aux hybrides, quand elles existent
    "hyb": ["hybride", "type hybride", "hybridation", "type d hybridation"],
    "elec_kw": ["puissance nominale electrique"],
}


def find_cols(header):
    h = [norm(x) for x in header]
    out = {}
    for key, names in COLS.items():
        for n in names:
            if n in h:
                out[key] = h.index(n)
                break
        if key not in out:  # correspondance partielle (« masse vide euro min (kg) »…)
            for i, x in enumerate(h):
                if any(x.startswith(n) for n in names):
                    out[key] = i
                    break
    return out


def fuel_of(v):
    """(carburant, hybride) d'après le code ou le libellé d'énergie de l'ADEME, ou None (électrique, GNV…)."""
    s = norm(v).upper()
    if not s or "ELECTRIC" == s or s in ("EL", "ELECTRIQUE"):
        return None
    if s in ("GN", "GNV") or "GAZ NAT" in s or "GNV" in s:
        return None
    hybrid = ""
    if "ELEC" in s or "HYBR" in s or s in ("EH", "EE", "GH", "GL", "NH", "NE"):
        # Codes de la carte grise : EH/GH = hybride non rechargeable, EE/GL = rechargeable (essence / gazole).
        # Libellés Car Labelling : « ESS+ELEC HNR » (non rechargeable), « ESS+ELEC HR » (rechargeable)…
        words = s.split()
        rech = s in ("EE", "GL") or "HR" in words or ("RECHARGEABLE" in s and "NON RECHARGEABLE" not in s) \
            or "PLUG" in s or "PHEV" in s
        if "HNR" in words or "NON RECHARGEABLE" in s:
            rech = False
        hybrid = "phev" if rech else "hev"
        if "LEGER" in s or "MILD" in s or "MICRO" in s:
            hybrid = "mhev"
    if "SUPERETH" in s or s in ("FE", "E85") or "ETHANOL" in s:
        return "e85", hybrid
    if "GPL" in s or "G P L" in s or s.startswith("GP") or s.endswith(" GP"):
        return "gpl", hybrid
    if s in ("GH", "GL") or s.startswith("GO") or "GAZOLE" in s or "DIESEL" in s or s.startswith("GAZ"):
        return "diesel", hybrid
    if hybrid or s.startswith("ES") or "ESSENCE" in s:
        return "essence", hybrid
    return None


# Hybride non rechargeable qui est en fait une hybride légère (48 V, alterno-démarreur)
MILD = re.compile(r"\b(MHEV|MILD|48 ?V|SHVS|SMART ?HYBRID|E ?BOOST|MICRO ?HYBRID|HYBRID ?48)\b")


def hybrid_of(raw_fuel, version, hyb_col, elec_kw=None):
    f = fuel_of(raw_fuel)
    if not f:
        return None
    fuel, hybrid = f
    extra = norm(hyb_col).upper()
    if extra:
        if "LEGER" in extra or "MILD" in extra or "MICRO" in extra:
            hybrid = "mhev"
        elif "RECHARGEABLE" in extra and "NON" not in extra:
            hybrid = "phev"
        elif extra in ("OUI", "O", "OUI NON RECHARGEABLE") and not hybrid:
            hybrid = "hev"
    if hybrid == "hev" and MILD.search(norm(version).upper()):
        hybrid = "mhev"
    # Moteur électrique de moins de 25 kW : alterno-démarreur d'une hybride légère (une hybride complète en a 40 à 80)
    if hybrid == "hev" and elec_kw and 0 < elec_kw <= 25:
        hybrid = "mhev"
    return fuel, hybrid


def num(v):
    try:
        return float(str(v).replace(",", ".").strip())
    except ValueError:
        return None


def box_of(row, c):
    raw = str(row[c["box"]]).strip().upper() if "box" in c and c["box"] < len(row) else ""
    gears = None
    if "gears" in c and c["gears"] < len(row):
        g = num(row[c["gears"]])
        gears = int(g) if g else None
    m = re.match(r"^([MAVDS])\s*(\d+)?", raw)
    kind = ""
    if raw.startswith("AUTO") or (m and m.group(1) in ("A", "V", "D")) or "VARIATION" in raw:
        kind = "A"
    elif raw.startswith("MANU") or (m and m.group(1) == "M"):
        kind = "M"
    if m and m.group(2) and not gears:
        gears = int(m.group(2))
    return kind, (gears or 0)


def clean(s):
    return re.sub(r"\s+", " ", str(s or "")).strip()


def add_rows(table, rows, year, label):
    if not rows:
        return
    c = find_cols(rows[0])
    if not c and len(rows[0]) >= 8 and fuel_of(rows[0][4]):
        # Fichier sans ligne d'en-tête (2006) : marque, modèle-version, CNIT, type, carburant, CV, kW, boîte…
        c = {"make": 0, "model": 1, "fuel": 4, "kw": 6, "box": 7}
        rows = [["(sans en-tête)"]] + rows
    print(f"{label} : {len(rows) - 1} lignes, colonnes trouvées {sorted(c)}")
    print(f"  en-tête : {str(rows[0][:40])[:900]}")
    if not all(k in c for k in ("make", "model", "fuel")):
        print("  [!] colonnes indispensables absentes, fichier ignoré")
        return
    n = 0
    seen = {}
    for r in rows[1:]:
        if len(r) <= max(c.values()):
            continue
        raw = clean(r[c["fuel"]]).upper()
        hyb_raw = clean(r[c["hyb"]]) if "hyb" in c else ""
        seen[(raw, hyb_raw)] = seen.get((raw, hyb_raw), 0) + 1
        version0 = clean(r[c["version"]]) if "version" in c else ""
        ekw = num(r[c["elec_kw"]]) if "elec_kw" in c else None
        fh = hybrid_of(raw, version0 + " " + clean(r[c["model"]]), hyb_raw, ekw)
        if not fh:
            continue
        fuel, hybrid = fh
        make = clean(r[c["make"]]).upper().replace("B.M.W.", "BMW")
        model = clean(r[c["model"]])
        if not make or not model:
            continue
        version = clean(r[c["version"]]) if "version" in c else ""
        kw = num(r[c["kw"]]) if "kw" in c else None
        kind, gears = box_of(r, c)
        mass = num(r[c["mass"]]) if "mass" in c else None
        displ = num(r[c["displ"]]) if "displ" in c else None
        key = (make, model.upper(), version.upper(), fuel, round(kw or 0), kind, hybrid)
        e = table.get(key)
        if e is None:
            table[key] = [make, model, version, fuel, round(kw or 0), kind, gears,
                          round(mass or 0), round(displ or 0), year, year, hybrid]
        else:
            e[9] = min(e[9], year); e[10] = max(e[10], year)
            if not e[6] and gears: e[6] = gears
            if not e[7] and mass: e[7] = round(mass)
            if not e[8] and displ: e[8] = round(displ)
        n += 1
    print(f"  {n} lignes retenues")
    # Énergies rencontrées (contrôle du classement des hybrides)
    for (raw, hyb), k in sorted(seen.items(), key=lambda x: -x[1])[:25]:
        print(f"    énergie {raw!r}" + (f" / hybride {hyb!r}" if hyb else "") + f" : {k} → {hybrid_of(raw, '', hyb)}")


def read_csv_bytes(b):
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            t = b.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    sep = ";" if t.count(";") > t.count(",") else ","
    return [row for row in csv.reader(io.StringIO(t), delimiter=sep)]


def read_xls_bytes(b):
    import xlrd
    book = xlrd.open_workbook(file_contents=b)
    sh = book.sheet_by_index(0)
    rows = [[sh.cell_value(i, j) for j in range(sh.ncols)] for i in range(sh.nrows)]
    # La ligne d'en-tête n'est pas toujours la première : on cherche celle qui contient « marque »
    for i, r in enumerate(rows[:15]):
        if any(norm(x) in ("lib mrq", "marque", "lib mrq doss") for x in r):
            return rows[i:]
    return rows


def main(out_path):
    table = {}
    meta = json.loads(get(OLD_DATASET))
    for res in meta["resources"]:
        m = re.match(r"^\[(\d{4})\]", res.get("title", ""))
        if not m:
            continue
        year = int(m.group(1))
        try:
            z = zipfile.ZipFile(io.BytesIO(get(res["url"])))
        except Exception as e:
            print(f"[{year}] archive illisible : {e}")
            continue
        for name in z.namelist():
            b = z.read(name)
            try:
                if name.lower().endswith((".csv", ".txt")):
                    add_rows(table, read_csv_bytes(b), year, f"[{year}] {name}")
                elif name.lower().endswith((".xls", ".xlsx")):
                    add_rows(table, read_xls_bytes(b), year, f"[{year}] {name}")
            except Exception as e:
                print(f"[{year}] {name} illisible : {e}")
    # Véhicules neufs actuels
    cur = time.gmtime().tm_year
    try:
        add_rows(table, read_csv_bytes(get(CAR_LABELLING)), cur, "[Car Labelling]")
    except Exception as e:
        print(f"Car Labelling indisponible : {e}")

    rows = sorted(table.values(), key=lambda e: (e[0], e[1].upper(), e[2].upper()))
    data = {
        "v": 2,
        "source": "ADEME – données ouvertes (Licence Ouverte 2.0) : véhicules commercialisés en France 2006-2015 et Car Labelling",
        "generated": int(time.time() * 1000),
        "rows": rows,
    }
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with gzip.open(out_path, "wb", compresslevel=9) as f:
        f.write(raw)
    makes = len({r[0] for r in rows})
    print(f"\nTotal : {len(rows)} versions, {makes} marques, {len(raw) // 1024} Ko ({out_path})")
    # Résumé visible sur la page de l'exécution GitHub
    import os
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if summ:
        years = {}
        for r in rows:
            for y in range(r[9], r[10] + 1):
                years[y] = years.get(y, 0) + 1
        with open(summ, "a", encoding="utf-8") as f:
            f.write(f"## Base des modèles\n\n{len(rows)} versions, {makes} marques, {len(raw) // 1024} Ko\n\n")
            f.write("Versions par année : " + ", ".join(f"{y}: {n}" for y, n in sorted(years.items())) + "\n\n")
            f.write("Exemples (BMW 318d) :\n\n")
            for r in [r for r in rows if r[0] == "BMW" and "318D" in (r[1] + " " + r[2]).upper()][:12]:
                f.write(f"- {r}\n")
            f.write("\nExemples (Clio) :\n\n")
            for r in [r for r in rows if "CLIO" in r[1].upper()][:8]:
                f.write(f"- {r}\n")
            hy = {}
            for r in rows:
                hy[r[11]] = hy.get(r[11], 0) + 1
            f.write("\nHybrides : " + ", ".join(f"{k or 'aucune'}: {n}" for k, n in sorted(hy.items())) + "\n\n")
            for label, test in [("Toyota Yaris hybride", lambda r: r[0] == "TOYOTA" and "YARIS" in r[1].upper() and r[11]),
                                ("Rechargeables", lambda r: r[11] == "phev"), ("Légères", lambda r: r[11] == "mhev")]:
                f.write(f"\n{label} :\n\n")
                for r in [r for r in rows if test(r)][-8:]:
                    f.write(f"- {r}\n")
    if len(rows) < 1000:
        print("[!] Trop peu de versions : échec")
        sys.exit(1)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "vehicules.json.gz")
