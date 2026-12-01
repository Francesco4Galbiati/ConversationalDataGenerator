"""How often are the generated substance facts right? Every substance, precursor and functional group of a run is
compared with PubChem (needs the network the first time; then resources/cache/pubchem.json).

    python tools/check_substance_facts.py resources/output/OntoPFAS/gpt-oss:120b/1to1/10000t/v5_A_B [more runs ...]

For each run:
  substances / precursors   how many were registered, how many distinct compounds, how many PubChem does not know
  CAS, carbons, ether, family   share of the known ones whose value matches PubChem (and the structure, chem_facts.py);
                            carbons = all carbon atoms in the molecule (OntoPFAS: "number of atoms of carbons in the
                            molecule"); family = a class that is true of the compound (most specific: the exact one)
  functional group          share of AssignFunctionalGroup answers whose group matches the substance's structure
  precursor -> product      share of precursors (in resources/reference/pfas_candidates.json) attached to a substance
                            they are known to degrade into
  CAS uniqueness            CAS numbers that appear on more than one entity (substances and precursors together)
"""
import collections
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from pubchem import resolve, compound_facts   # noqa: E402

LINE = re.compile(r"^(\w+): (\{.*\})$")


def turns(run):
    out = []
    for line in open(os.path.join(run, "triples.json")):
        m = LINE.match(line.strip())
        if m:
            try:
                out.append((m.group(1), json.loads(m.group(2))))
            except ValueError:
                pass
    return out


def pct(a, b):
    return f"{a}/{b} ({100 * a / b:.0f}%)" if b else "-"


def check(run, products):
    t = turns(run)
    by_id, rows = {}, {"RegisterPfasSubstance": [], "AddPrecursor": []}
    score = collections.Counter()
    for intent, a in t:
        if intent not in rows:
            continue
        p = "pfas_" if intent == "RegisterPfasSubstance" else "precursor_"
        name = str(a.get(p + "name") or "").strip()
        found = resolve(name) if name else None
        f = compound_facts(found, name) if found else {}
        rows[intent].append((name, found))
        if intent == "RegisterPfasSubstance":
            by_id[str(a.get("pfas_id"))] = (name, found, f)
        if not found:
            continue
        k = intent
        score[k, "known"] += 1
        score[k, "cas"] += str(a.get(p + "cas_number")) in found["cas"]
        if f.get("carbons"):
            score[k, "carbons_n"] += 1
            score[k, "carbons"] += str(a.get(p + "number_of_carbons")).strip() == str(f["carbons"])
        if intent == "RegisterPfasSubstance":
            score[k, "ether_n"] += 1
            score[k, "ether"] += str(a.get("pfas_is_ether")).lower() == f.get("ether")
            if f.get("family"):
                score[k, "family_n"] += 1
                score[k, "family"] += a.get("pfas_family") in f.get("families", [f["family"]])
                score[k, "family_strict"] += a.get("pfas_family") == f["family"]
        else:
            target = by_id.get(str(a.get("pfas_id")))
            if name in products and target and target[1]:
                score[k, "product_n"] += 1
                score[k, "product"] += target[1]["id"] in {(resolve(x) or {}).get("id") for x in products[name]}
    for intent, a in t:
        if intent == "AssignFunctionalGroup":
            target = by_id.get(str(a.get("pfas_id")))
            if target and target[2].get("group"):
                score["group_n"] += 1
                score["group"] += a.get("functional_group_name") == target[2]["group"]
    print(f"=== {run}")
    for intent, label in (("RegisterPfasSubstance", "substances"), ("AddPrecursor", "precursors")):
        r = rows[intent]
        distinct = len({f["id"] for _, f in r if f})
        unknown = sum(1 for _, f in r if not f)
        known = score[intent, "known"]
        line = (f"  {label}: {len(r)} registered, {distinct} distinct compounds, {unknown} unknown to PubChem"
                f" | CAS {pct(score[intent, 'cas'], known)}, carbons {pct(score[intent, 'carbons'], score[intent, 'carbons_n'])}")
        if intent == "RegisterPfasSubstance":
            line += (f", ether {pct(score[intent, 'ether'], score[intent, 'ether_n'])}"
                     f", family {pct(score[intent, 'family'], score[intent, 'family_n'])}"
                     f" (most specific {pct(score[intent, 'family_strict'], score[intent, 'family_n'])})")
        else:
            line += f", degrades into its substance {pct(score[intent, 'product'], score[intent, 'product_n'])}"
        print(line)
    print(f"  functional groups matching the structure: {pct(score['group'], score['group_n'])}")
    owners = collections.defaultdict(set)
    for intent, a in t:
        for slot, value in a.items():
            if slot.endswith("_cas_number") and value not in (None, "None", ""):
                owners[str(value).strip()].add(str(a.get(slot[: -len("cas_number")] + "id")))
    shared = {cas: ids for cas, ids in owners.items() if len(ids) > 1}
    print(f"  CAS numbers given to more than one entity: {len(shared)} of {len(owners)}"
          + (f" (e.g. {', '.join(list(shared)[:3])})" if shared else ""))


if __name__ == "__main__":
    pool = json.load(open(os.getenv("CDG_PFAS_CANDIDATES", "resources/reference/pfas_candidates.json")))
    for run in sys.argv[1:]:
        try:
            check(run, pool["precursors"])
        except OSError as e:
            print(f"=== {run}: PubChem not reachable ({e})")
