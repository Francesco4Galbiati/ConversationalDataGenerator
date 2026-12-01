"""How much would grounding substances in PubChem help? Looks up every substance and precursor name a run
generated (PubChem resolves names, synonyms and acronyms), and compares the model's CAS number with the CAS
numbers PubChem lists among the compound's synonyms.

    python tools/check_pubchem.py "resources/output/OntoPFAS/gpt-oss:120b/1to1/10000t/schedule/triples.json"

Needs internet access to pubchem.ncbi.nlm.nih.gov (standard library only). PubChem asks for at most
5 requests per second; the script stays below that, so 80 names take about half a minute.
"""
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/name/{}/synonyms/JSON"
CAS = re.compile(r"^\d{2,7}-\d{2}-\d$")


def generated(path):
    pairs = []
    for line in open(path, encoding="utf-8"):
        m = re.match(r"^\s*(\w+)\s*:\s*(\{.*\})\s*$", line)
        if not m:
            continue
        try:
            a = json.loads(m.group(2))
        except json.JSONDecodeError:
            continue
        for name_slot, cas_slot in (("pfas_name", "pfas_cas_number"), ("precursor_name", "precursor_cas_number")):
            if a.get(name_slot):
                pairs.append((str(a[name_slot]).strip(), str(a.get(cas_slot) or "").strip()))
    return pairs


def lookup(name):
    """(found, set of CAS numbers) for a name; found=False when PubChem has no compound by that name."""
    url = API.format(urllib.parse.quote(name, safe=""))
    req = urllib.request.Request(url, headers={"User-Agent": "CDG-research-check/0.1 (academic project)"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            info = json.load(r)["InformationList"]["Information"]
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False, set()
        raise
    cas = {s for entry in info for s in entry.get("Synonym", []) if CAS.match(s)}
    return True, cas


if __name__ == "__main__":
    pairs = generated(sys.argv[1])
    distinct = sorted({n for n, _ in pairs})
    found = {}
    for n in distinct:
        found[n] = lookup(n)
        time.sleep(0.3)
    real = [n for n in distinct if found[n][0]]
    with_cas = [n for n in real if found[n][1]]
    print(f"{len(pairs)} substances/precursors generated, {len(distinct)} distinct names")
    print(f"names that PubChem resolves to a compound: {len(real)}/{len(distinct)} ({len(real) / len(distinct):.0%}), "
          f"of which with a CAS number: {len(with_cas)}")
    checked = [(n, c) for n, c in pairs if found[n][1]]
    right = sum(1 for n, c in checked if c in found[n][1])
    print(f"generated CAS numbers that are a CAS number of that compound: {right}/{len(checked)} ({right / max(len(checked), 1):.0%})")
    uses = {n: sum(1 for m, _ in pairs if m == n) for n in distinct}
    unknown = [n for n in distinct if not found[n][0]]
    print(f"\nnames PubChem does not know ({len(unknown)}, {sum(uses[n] for n in unknown)} of {len(pairs)} registrations):", unknown)
    print("\nexamples of wrong CAS:", [(n, c, sorted(found[n][1])[:3]) for n, c in checked if c not in found[n][1]][:8])
