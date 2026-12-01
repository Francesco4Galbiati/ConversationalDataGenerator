"""PubChem lookups shared by grounding.py (during a run) and tools/check_substance_facts.py (after a run).

resolve(name) -> {'id': 'pubchem:<cid>' | 'polymer:<NAME>', 'cas': [...]} or None (unknown);
compound_facts(found, name) -> carbons, ether, family, functional group (chem_facts.py), from formula and SMILES.
Everything is cached in resources/cache/pubchem.json, so a second run, or the check of an old run, needs few requests.
Both raise OSError when PubChem cannot be reached.
"""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from chem_facts import facts as derive_facts

API = "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/name/{}/synonyms/JSON"
PROPS = "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/cid/{}/property/MolecularFormula,{}/JSON"
SMILES_NAMES = ("SMILES", "CanonicalSMILES")       # PubChem renamed CanonicalSMILES in 2025; try both
CAS = re.compile(r"^\d{2,7}-\d{2}-\d$")
POLYMERS = {   # fluoropolymers: CAS numbers of the polymers (not single compounds, so not in PubChem's compounds)
    "PTFE": "9002-84-0", "PVDF": "24937-79-9", "FEP": "25067-11-2", "ETFE": "25038-71-5",
    "ECTFE": "25101-45-5", "PFA": "26655-00-5", "PFPE": "69991-67-9",
}
CACHE_FILE = os.getenv("CDG_PUBCHEM_CACHE", "./resources/cache/pubchem.json")
_cache = None


def _load_cache():
    global _cache
    if _cache is None:
        try:
            _cache = json.load(open(CACHE_FILE))
        except (OSError, ValueError):
            _cache = {}
    return _cache


def _save_cache():
    try:
        os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
        json.dump(_cache, open(CACHE_FILE, "w"), indent=0)
    except OSError:
        pass


def variants(name):
    """Spellings to try: as given, '6:2FTS' -> '6:2 FTS', 'F53B' -> 'F-53B'."""
    n = name.strip()
    out = [n, re.sub(r"^(\d+:\d+)(\S)", r"\1 \2", n), re.sub(r"^([A-Za-z]+)(\d)", r"\1-\2", n)]
    return list(dict.fromkeys(v for v in out if v))


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "CDG-research/0.1 (academic project)"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def _pubchem(name):
    """(cid, [CAS numbers]) or (None, []) if unknown. Raises OSError on network problems."""
    try:
        info = _get(API.format(urllib.parse.quote(name, safe="")))["InformationList"]["Information"]
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None, []
        raise OSError(str(e))
    first = info[0]
    return first.get("CID"), [s for s in first.get("Synonym", []) if CAS.match(s)]


def resolve(name):
    """{'id': ..., 'cas': [...]} for a known substance, None if unknown. Raises OSError if PubChem is unreachable."""
    key = name.strip().upper()
    if key in POLYMERS:
        return {"id": f"polymer:{key}", "cas": [POLYMERS[key]]}
    cache = _load_cache()
    if key in cache:
        return cache[key]
    result = None
    for v in variants(name):
        cid, cas = _pubchem(v)
        time.sleep(0.25)                       # PubChem: at most 5 requests per second
        if cid is not None:
            result = {"id": f"pubchem:{cid}", "cas": cas}
            break
    cache[key] = result
    _save_cache()
    return result


def compound_facts(found, name=""):
    """Facts derived from the structure of a resolved compound: carbons, ether, family, group (chem_facts.py).
    Cached under 'FACTS:<id>'. Raises OSError if PubChem is unreachable."""
    if found is None:
        return {}
    if found["id"].startswith("polymer:"):
        return derive_facts(None, None, name=found["id"].split(":", 1)[1], polymer=True)
    cache = _load_cache()
    key = "FACTS:" + found["id"]
    if key not in cache:
        cid = found["id"].split(":", 1)[1]
        props = {}
        for smiles_name in SMILES_NAMES:
            try:
                props = _get(PROPS.format(cid, smiles_name))["PropertyTable"]["Properties"][0]
                break
            except urllib.error.HTTPError as e:
                if e.code not in (400, 404):
                    raise OSError(str(e))
        time.sleep(0.25)
        smiles = next((v for k, v in props.items() if "SMILES" in k), None)
        cache[key] = {"formula": props.get("MolecularFormula"), "smiles": smiles}
        _save_cache()
    raw = cache[key]
    return derive_facts(raw["formula"], raw["smiles"], name=name, cas=found.get("cas", ()))
