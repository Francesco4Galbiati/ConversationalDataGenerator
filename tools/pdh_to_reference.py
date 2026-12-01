"""Turn PFAS Data Hub measurements into OntoPFAS reference files, in the same form as the
authors' export (resources/reference/ontopfas/measurement_0.ttl).

The authors' files are one PDH dataset each: measurement_0.ttl is PDH dataset 10
("15 textile facilities emitting PFAS", 9 sites, 16 values). This script writes more of
them, one file per PDH dataset (measurement_<dataset_id>.ttl), with the same mapping:

  row (a sampling site)  -> location_<r> (wgs:lat/long), City (by name) in Country
  each detected value    -> sosa:Observation: measuredPfas <CAS>, hasSimpleResult, resultTime
                            (year), measuredIn location, matrix ENVO_01000408_0, dc:source
                            Dataset (titled by the PDH data_collection_method), site, type,
                            sector, source_text/type/url
  substance              -> ns1:Pfoa for 335-67-1, ns1:Pfos for 1763-23-1, ns1:Pfas otherwise

Values below the detection limit ("less_than" in the PDH, most of the data) have no measured
value; they are skipped unless --nondetects limit, which writes the limit as the value.
The merged reference is then built with the existing normalizer:

    python tools/pdh_to_reference.py resources/reference/pdh/full.parquet \
        resources/reference/pdh/calib --split calib --max_rows 40
    python output_parsing/normalize_reference_ontopfas.py resources/reference/pdh/calib \
        resources/reference/pdh_calib_reference.ttl

--split assigns every PDH measurement dataset, at random with --seed, to calib or eval, so the
two references share no dataset (and so no site). Dataset 10, the one the generator was
already tuned on, is always in calib.
"""
import argparse
import json
import random
import re
import shutil
from pathlib import Path

import duckdb

PREFIXES = """@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
@prefix dc: <http://purl.org/dc/elements/1.1/> .
@prefix ns1: <https://w3id.org/OntoPFAS#> .
@prefix ns2: <http://schema/org/> .
@prefix ns3: <https://www.w3.org/TR/vocab-dcat-3/#Property:> .
@prefix sosa: <http://www.w3.org/ns/sosa/> .
@prefix wgs: <https://www.w3.org/2003/01/geo/wgs84_pos#> .

"""
SPECIAL = {"335-67-1": "ns1:Pfoa", "1763-23-1": "ns1:Pfos"}
TEXT = [("site", "name"), ("type", "type"), ("sector", "sector"), ("source_text", "source_text"),
        ("source_type", "source_type"), ("source_url", "source_url")]
COLUMNS = ("name, city, country, lat, lon, type, sector, source_type, source_text, source_url, "
           "data_collection_method, pfas_values, details, year")
CAS = re.compile(r"\d{2,7}-\d{2}-\d")
AUTHORS_FILES = ["known_pfas_user_0.ttl", "pfas_production_facility_0.ttl", "presumptive_0.ttl"]


def lit(text):
    text = str(text).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "")
    return f'"{text}"^^xsd:string'


def present(v):
    return v is not None and v == v and str(v).strip() != ""


def split_datasets(con, seed):
    ids = [r[0] for r in con.execute(
        "select distinct dataset_id from p where category='Measurement' order by 1").fetchall()]
    rest = [i for i in ids if i != 10]
    random.Random(seed).shuffle(rest)
    half = len(rest) // 2
    return {"calib": sorted([10] + rest[:half]), "eval": sorted(rest[half:]), "all": ids}


def convert(con, dataset_id, out, max_rows, nondetects, seed, link_locations):
    rows = con.execute(f"select {COLUMNS} from p where category='Measurement' and dataset_id=? "
                       "order by lat, lon, year, name", [dataset_id]).fetchall()
    if max_rows and len(rows) > max_rows:
        rows = random.Random(seed * 1000 + dataset_id).sample(rows, max_rows)
    countries, cities, datasets, substances = {}, {}, {}, set()
    body, stats = [], {"rows": 0, "observations": 0, "nondetects": 0}
    for r, row in enumerate(rows):
        d = dict(zip([c.strip() for c in COLUMNS.split(",")], row))
        values = json.loads(d["pfas_values"] or "[]")
        obs = []
        for v in values:
            value = v.get("value")
            if value is None and nondetects == "limit":
                value = v.get("less_than")
            if value is None:
                stats["nondetects"] += 1
                continue
            if not CAS.fullmatch(str(v.get("cas_id") or "").strip()):     # a few rows say "IGNORE"
                continue
            obs.append((v["cas_id"].strip(), float(value)))
        if not obs:
            continue
        stats["rows"] += 1
        city = None
        if present(d["country"]):
            country = countries.setdefault(d["country"], len(countries))
            if present(d["city"]):
                city = cities.setdefault((d["city"], d["country"]), (len(cities), country))[0]
        loc = f"<https://www.w3.org/2003/01/geo/location_{r}>"
        lines = [f"{loc} a <https://www.w3.org/2003/01/geo/location>"]
        if present(d["lat"]):
            lines += [f'    wgs:lat "{d["lat"]}"^^xsd:decimal', f'    wgs:long "{d["lon"]}"^^xsd:decimal']
        if link_locations and city is not None:
            lines.append(f"    ns2:containedInPlace ns2:City_{city}")
        body.append(" ;\n".join(lines) + " .\n")
        method = d["data_collection_method"] if present(d["data_collection_method"]) else "Unknown"
        ds = datasets.setdefault(method, len(datasets))
        for k, (cas, value) in enumerate(obs):
            substances.add(cas)
            lines = [f"sosa:Observation_{r * 1000 + k} a sosa:Observation",
                     f"    dc:source <https://www.w3.org/ns/dcat#Dataset_{ds}>",
                     f"    ns1:measuredIn {loc}",
                     "    ns1:matrix <http://purl.obolibrary.org/obo/ENVO_01000408_0>",
                     f"    ns1:measuredPfas <{cas}>",
                     f'    sosa:hasSimpleResult "{value}"^^xsd:decimal']
            if present(d["year"]):
                lines.append(f'    sosa:resultTime "{int(d["year"])}"')
            if present(d["details"]) and d["details"] != "{}":
                lines.append(f"    ns1:maps_link {lit(d['details'])}")
            lines += [f"    ns1:{p} {lit(d[c])}" for p, c in TEXT if present(d[c])]
            body.append(" ;\n".join(lines) + " .\n")
            stats["observations"] += 1
    if not stats["observations"]:
        return stats
    head = [f"ns2:Country_{i} a ns2:Country ;\n    ns2:name {lit(n)} .\n" for n, i in countries.items()]
    head += [f"ns2:City_{i} a ns2:City ;\n    ns2:containedInPlace ns2:Country_{c} ;\n    ns2:name {lit(n)} .\n"
             for (n, _), (i, c) in cities.items()]
    head += [f"<https://www.w3.org/ns/dcat#Dataset_{i}> a <https://www.w3.org/ns/dcat#Dataset> ;\n"
             f"    ns3:resource_title {lit(m)} .\n" for m, i in datasets.items()]
    head += [f"<{cas}> a {SPECIAL.get(cas, 'ns1:Pfas')} .\n" for cas in sorted(substances)]
    head.append("<http://purl.obolibrary.org/obo/ENVO_01000408_0> a <http://purl.obolibrary.org/obo/ENVO_01000408> .\n")
    (out / f"measurement_{dataset_id}.ttl").write_text(PREFIXES + "\n".join(head + body), encoding="utf-8")
    return stats


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("parquet", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--split", choices=["calib", "eval", "all"], default="all")
    ap.add_argument("--datasets", help="comma-separated PDH dataset ids (overrides --split)")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--max_rows", type=int, default=0, help="sample at most this many sites per dataset (0 = all)")
    ap.add_argument("--nondetects", choices=["skip", "limit"], default="skip")
    ap.add_argument("--link_locations", action="store_true",
                    help="also link each sampling location to its city (the authors' export does not)")
    ap.add_argument("--authors", type=Path, default=Path("resources/reference/ontopfas"),
                    help="folder of the authors' files; the non-measurement ones are copied alongside")
    args = ap.parse_args()

    con = duckdb.connect()
    con.execute("SET memory_limit='3GB'")
    con.execute(f"create view p as select * from read_parquet('{args.parquet}')")
    if args.datasets:
        ids = [int(x) for x in args.datasets.split(",")]
    else:
        ids = split_datasets(con, args.seed)[args.split]
    args.out.mkdir(parents=True, exist_ok=True)
    for name in AUTHORS_FILES:
        if (args.authors / name).exists():
            shutil.copy(args.authors / name, args.out / name)
    total = {"rows": 0, "observations": 0, "nondetects": 0, "files": 0}
    for i in ids:
        s = convert(con, i, args.out, args.max_rows, args.nondetects, args.seed, args.link_locations)
        total["files"] += bool(s["observations"])
        for k in ("rows", "observations", "nondetects"):
            total[k] += s[k]
        print(f"dataset {i:>4}: {s['rows']:>6} sites  {s['observations']:>7} values  {s['nondetects']:>7} non-detects skipped")
    (args.out / "datasets.json").write_text(json.dumps(
        {"split": args.split, "seed": args.seed, "max_rows": args.max_rows, "nondetects": args.nondetects,
         "datasets": ids}, indent=1))
    print(f"{total['files']} files, {total['rows']} sites, {total['observations']} values "
          f"({total['nondetects']} non-detects skipped) -> {args.out}")


if __name__ == "__main__":
    main()
