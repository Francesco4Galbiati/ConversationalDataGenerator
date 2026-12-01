"""Check a candidate pool against PubChem and keep only what PubChem resolves (needs the network, not the VPN).

    python tools/validate_candidates.py resources/reference/pfas_candidates_large_draft.json \
                                        resources/reference/pfas_candidates_large.json

For every substance and precursor name: look it up (pubchem.resolve), drop it if PubChem does not know it, drop it if
it is the same compound as a name kept before it (synonyms), and fetch its structure facts so the run finds them in
the cache. For a precursor, its products must resolve too; a precursor with no resolvable product is dropped.
Prints what was kept and dropped. Use the result in a run with
    CDG_PFAS_CANDIDATES=resources/reference/pfas_candidates_large.json
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from pubchem import resolve, compound_facts   # noqa: E402


def main(src, dst):
    draft = json.load(open(src))
    seen, dropped = {}, []
    subs = []
    for name in draft["substances"]:
        found = resolve(name)
        if not found:
            dropped.append(f"substance {name}: unknown to PubChem")
            continue
        if found["id"] in seen:
            dropped.append(f"substance {name}: same compound as {seen[found['id']]}")
            continue
        f = compound_facts(found, name)
        seen[found["id"]] = name
        subs.append(name)
        print(f"  ok  {name:16} {found['id']:18} {f.get('carbons')} C, {f.get('family')}")
    pre, seen_pre = {}, {}
    for name, products in draft["precursors"].items():
        found = resolve(name)
        if not found:
            dropped.append(f"precursor {name}: unknown to PubChem")
            continue
        if found["id"] in seen_pre:
            dropped.append(f"precursor {name}: same compound as {seen_pre[found['id']]}")
            continue
        kept = [p for p in products if resolve(p)]
        if not kept:
            dropped.append(f"precursor {name}: none of its products resolves")
            continue
        compound_facts(found, name)
        seen_pre[found["id"]] = name
        pre[name] = kept
        print(f"  ok  {name:24} -> {', '.join(kept)}")
    out = {"_note": "Validated against PubChem by tools/validate_candidates.py from " + os.path.basename(src) + ". "
                    + draft.get("_note", "").replace("DRAFT, not validated: run tools/validate_candidates.py, which keeps only what PubChem resolves. ", ""),
           "substances": subs, "precursors": pre}
    json.dump(out, open(dst, "w"), indent=1)
    print(f"\nkept {len(subs)} substances and {len(pre)} precursors -> {dst}")
    if dropped:
        print(f"dropped {len(dropped)}:\n  " + "\n  ".join(dropped))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
