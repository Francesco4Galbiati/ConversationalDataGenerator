"""How much would grounding substances in Wikidata help? Looks up every substance and precursor name a run
generated, and compares the CAS number the model gave with the one in Wikidata (property P231).

    python tools/check_wikidata.py "resources/output/OntoPFAS/gpt-oss:120b/1to1/10000t/schedule/triples.json"

Needs internet access to query.wikidata.org (standard library only, no extra package).
"""
import collections
import json
import re
import sys
import time
import urllib.parse
import urllib.request

ENDPOINT = "https://query.wikidata.org/sparql"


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


def lookup(names):
    """name -> set of CAS numbers of Wikidata items whose English label or alias is exactly that name."""
    found = collections.defaultdict(set)
    names = sorted(set(names))
    for i in range(0, len(names), 40):
        values = " ".join(json.dumps(n) + "@en" for n in names[i:i + 40])
        query = ("SELECT ?n ?cas WHERE { VALUES ?n { " + values + " } "
                 "?item rdfs:label|skos:altLabel ?n ; wdt:P231 ?cas . }")
        url = ENDPOINT + "?" + urllib.parse.urlencode({"query": query, "format": "json"})
        req = urllib.request.Request(url, headers={"User-Agent": "CDG-research-check/0.1 (academic project)"})
        with urllib.request.urlopen(req, timeout=60) as r:
            for b in json.load(r)["results"]["bindings"]:
                found[b["n"]["value"]].add(b["cas"]["value"])
        time.sleep(1)
    return found


if __name__ == "__main__":
    pairs = generated(sys.argv[1])
    names = [n for n, _ in pairs]
    wd = lookup(names)
    distinct = sorted(set(names))
    known = [n for n in distinct if n in wd]
    print(f"{len(pairs)} substances/precursors generated, {len(distinct)} distinct names")
    print(f"names found in Wikidata with a CAS number: {len(known)}/{len(distinct)} ({len(known) / len(distinct):.0%})")
    checked = [(n, c) for n, c in pairs if n in wd]
    right = sum(1 for n, c in checked if c in wd[n])
    print(f"generated CAS numbers that match Wikidata, among the found names: {right}/{len(checked)} ({right / max(len(checked), 1):.0%})")
    print("\nnot found in Wikidata (first 25):", [n for n in distinct if n not in wd][:25])
    print("\nexamples of wrong CAS:", [(n, c, sorted(wd[n])) for n, c in checked if c not in wd[n]][:8])
