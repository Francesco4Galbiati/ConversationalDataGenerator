"""Build the pool of real PFAS candidates automatically from PubChem, sized for the run (--candidate_pool auto).

The witness picks the substances and precursors it registers from a pool of real compounds (--substance_candidates).
Instead of a hand-written list, this module downloads them from PubChem, as many as the run needs:

1. How many: from the contract, the expected number of RegisterPfasSubstance and AddPrecursor turns for --target
   triples (each intent's share of the cardinalities x turns, turns = target / triples per turn), with a margin.
2. Which: PubChem substructure searches (fastsubstructure, SMARTS) for each PFAS family the contract knows:
   perfluoroalkyl carboxylic, sulfonic and phosphonic acids, perfluoroether acids, fluorotelomer acids (substances);
   fluorotelomer alcohols, acrylates, methacrylates, iodides, phosphate esters, perfluoroalkyl sulfonamides and
   sulfonyl fluorides (precursors). Kept only: a single neutral molecule, no isotope labels, at most 70 heavy atoms,
   with a CAS number; ranked by how many names PubChem lists for it (well-documented compounds first).
3. What a precursor degrades into: from its structure (chem_facts.perfluoro_chain): an n:2 fluorotelomer gives the
   perfluoroalkyl carboxylic acids with n, n+1 and n-1 carbons; a perfluoroalkyl sulfonyl compound with n carbons
   gives the sulfonic acid with n carbons (and the carboxylic acid). Products are matched to the LINEAR acids of the
   pool (exact formula CnHF2n-1O2 or CnHF2n+1O3S, unbranched chain): branched, chlorinated or SF5 variants are not
   products. A precursor without any product in the pool is dropped.
4. Only what the run uses is stored (resources/cache/pfas_pool.json): PubChem id, name, CAS number, formula and the
   derived facts. The names and facts also go into the PubChem cache, so the run needs no further lookups for them.
If the stored pool is big enough for the run and was built by the current code, nothing is downloaded; a pool too
small, or built by an older version of this file or chem_facts.py, is rebuilt automatically. Raises OSError without
the network.
"""
import hashlib
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse

from chem_facts import facts as derive_facts, perfluoro_chain, is_linear
import pubchem

POOL_FILE = os.getenv("CDG_PFAS_POOL", "./resources/cache/pfas_pool.json")


def builder_version():
    """Fingerprint of the code that builds the pool (this file and chem_facts.py): when either changes, a stored
    pool no longer matches and is rebuilt automatically, so a stale pool never needs deleting by hand."""
    here = os.path.dirname(os.path.abspath(__file__))
    h = hashlib.sha256()
    for name in ("pfas_pool.py", "chem_facts.py"):
        h.update(open(os.path.join(here, name), "rb").read())
    return h.hexdigest()[:12]


BUILDER = builder_version()      # taken when the code is loaded: a build stamps the version that actually ran
SEARCH = "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/fastsubstructure/smarts/{}/cids/JSON?MaxRecords={}"
PROPS = "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/cid/{}/property/Title,MolecularFormula,Charge,HeavyAtomCount,{}/JSON"
SYNS = "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/cid/{}/synonyms/JSON"
CHAIN = "C(F)(F)C(F)(F)C(F)(F)"            # at least three perfluorinated carbons
SUBSTANCE_QUERIES = {
    "perfluoroalkyl carboxylic acids": "[OX2H1]C(=O)" + CHAIN,
    "perfluoroalkyl sulfonic acids": "[OX2H1]S(=O)(=O)" + CHAIN,
    "perfluoroalkyl phosphonic acids": "[OX2H1]P(=O)([OX2H1])C(F)(F)C(F)(F)",
    "perfluoroether carboxylic acids": "[OX2H1]C(=O)C(F)OC(F)(F)",
    "perfluoroether sulfonic acids": "[OX2H1]S(=O)(=O)C(F)(F)C(F)(F)OC(F)(F)",
    "fluorotelomer sulfonic acids": "[OX2H1]S(=O)(=O)[CH2][CH2]" + CHAIN,
    "fluorotelomer carboxylic acids": "[OX2H1]C(=O)[CH2]" + CHAIN,
}
PRECURSOR_QUERIES = {
    "fluorotelomer alcohols": "[OX2H1][CH2][CH2]" + CHAIN,
    "fluorotelomer acrylates": "[CH2]=[CH]C(=O)O[CH2][CH2]" + CHAIN,
    "fluorotelomer methacrylates": "[CH2]=C([CH3])C(=O)O[CH2][CH2]" + CHAIN,
    "fluorotelomer iodides": "I[CH2][CH2]" + CHAIN,
    "fluorotelomer phosphate esters": "P(=O)(O)O[CH2][CH2]" + CHAIN,
    "perfluoroalkyl sulfonamides": "NS(=O)(=O)" + CHAIN,
    "perfluoroalkyl sulfonyl fluorides": "FS(=O)(=O)" + CHAIN,
}
# names used in the PFAS literature (PFOA, PFHxS, 6:2 FTOH, N-EtFOSE, HFPO-DA, GenX, F-53B...); vendor codes and
# formulas that PubChem also lists as synonyms are not used: then the compound keeps PubChem's title
ACRONYM = re.compile(r"^(PF[A-Za-z0-9]{1,8}|HFPO-[A-Z]{2}|GenX|ADONA|F-53B|\d{1,2}Cl-PF[A-Za-z0-9]{2,8}|"
                     r"\d{1,2}:\d{1,2} ?[A-Za-z]{2,6}|N-?(Me|Et)?-?F[A-Za-z]{2,7}|(Me|Et)?F[BHO][a-z]?S[A-Za-z]{0,4})$")
CAS = pubchem.CAS


def expected_counts(ops, target):
    """Expected number of turns of each intent for `target` triples (schedule: shares follow the cardinalities)."""
    w = {i: max(ops[i]["preconditions"].get("cardinality") or 0, 0) for i in ops}
    total = sum(w.values()) or 1
    per_turn = sum(w[i] / total * len(ops[i]["postconditions"]["triples"]) for i in ops) or 1
    turns = target / per_turn
    return {i: turns * w[i] / total for i in ops}


def needed(ops, target, margin=1.5, extra=10):
    exp = expected_counts(ops, target)
    return {"substances": math.ceil(exp.get("RegisterPfasSubstance", 0) * margin) + extra,
            "precursors": math.ceil(exp.get("AddPrecursor", 0) * margin) + extra}


def _get(url):
    out = pubchem._get(url)
    time.sleep(0.25)                                   # PubChem: at most 5 requests per second
    return out


def _search(smarts, max_records):
    try:
        return _get(SEARCH.format(urllib.parse.quote(smarts, safe=""), max_records))["IdentifierList"]["CID"]
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return []
        raise OSError(str(e))


def _details(cids):
    """{cid: {title, formula, smiles, charge, heavy, cas: [...], names: n, acronym}} in batches of 100."""
    out = {}
    for i in range(0, len(cids), 100):
        batch = ",".join(map(str, cids[i:i + 100]))
        props = []
        for smiles_name in pubchem.SMILES_NAMES:
            try:
                props = _get(PROPS.format(batch, smiles_name))["PropertyTable"]["Properties"]
                break
            except urllib.error.HTTPError as e:
                if e.code not in (400, 404):
                    raise OSError(str(e))
        for p in props:
            out[p["CID"]] = {"title": p.get("Title"), "formula": p.get("MolecularFormula"),
                             "smiles": next((v for k, v in p.items() if "SMILES" in k), None),
                             "charge": p.get("Charge", 0), "heavy": p.get("HeavyAtomCount", 0)}
        try:
            info = _get(SYNS.format(batch))["InformationList"]["Information"]
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise OSError(str(e))
            info = []
        for s in info:
            d = out.get(s.get("CID"))
            if d is None:
                continue
            syn = s.get("Synonym", [])
            d["cas"] = [x for x in syn if CAS.match(x)]
            d["names"] = len(syn)
            acr = [x for x in syn[:60] if ACRONYM.match(x)]
            d["acronym"] = min(acr, key=len) if acr else None
    return out


def _usable(d):
    s = d.get("smiles") or ""
    return (d.get("cas") and d.get("charge", 0) == 0 and "." not in s and not re.search(r"\[\d", s)
            and 0 < d.get("heavy", 0) <= 70 and d.get("formula"))


_capped = False                                       # some search returned max_records hits: more exist


def _collect(queries, want, max_records):
    global _capped
    found = {}
    for label, smarts in queries.items():
        hits = _search(smarts, max_records)
        _capped = _capped or len(hits) >= max_records
        for cid in hits:
            found.setdefault(cid, label)
    details = _details(sorted(found))
    rows = []
    for cid, d in details.items():
        if not _usable(d):
            continue
        name = d["acronym"] or d["title"]
        rows.append({"cid": cid, "name": name, "cas": d["cas"][0], "all_cas": d["cas"], "formula": d["formula"],
                     "smiles": d["smiles"], "query": found[cid], "names": d.get("names", 0)})
    rows.sort(key=lambda r: -r["names"])
    seen, seen_cas, out = set(), set(), []
    for r in rows:                     # one entry per name (acronyms can be shared) and per CAS number
        if r["name"].upper() in seen or set(r["all_cas"]) & seen_cas:
            continue
        seen.add(r["name"].upper())
        seen_cas.update(r["all_cas"])
        out.append(r)
    return out[:want]


def build(ops, target, log=print):
    need = needed(ops, target)
    max_records = max(200, 4 * max(need.values()))
    global _capped
    while True:
        _capped = False
        log(f"PFAS pool: need {need['substances']} substances and {need['precursors']} precursors; "
            f"searching PubChem ({max_records} hits per query)...")
        subs = _collect(SUBSTANCE_QUERIES, 2 * need["substances"], max_records)
        for s in subs:
            f = derive_facts(s["formula"], s["smiles"], name=s["name"], cas=s["all_cas"])
            s.update({k: f.get(k) for k in ("carbons", "ether", "family", "families", "group")})
        subs = [s for s in subs if s.get("family")][:need["substances"]]   # only compounds that fit a contract class
        acids = {}            # (kind, carbons) -> cids of LINEAR perfluoroalkyl acids (CnHF2n-1O2, CnHF2n+1O3S)
        for s in subs:
            n = s.get("carbons") or 0
            if not is_linear(s["smiles"]):
                continue
            if s["formula"] == f"C{n}HF{2 * n - 1}O2":
                acids.setdefault(("carboxylic", n), []).append(s["cid"])
            if s["formula"] == f"C{n}HF{2 * n + 1}O3S":
                acids.setdefault(("sulfonic", n), []).append(s["cid"])
        pres, taken = [], {s["cid"] for s in subs}
        taken_cas = {c for s in subs for c in s["all_cas"]}
        for p in _collect(PRECURSOR_QUERIES, 3 * need["precursors"], max_records):
            if p["cid"] in taken or set(p["all_cas"]) & taken_cas:
                continue                               # one compound, one CAS number: in one list only
            n, kind = perfluoro_chain(p["smiles"])
            if not is_linear(p["smiles"], chain_only=True):
                continue                               # branched perfluoroalkyl chain: products not predictable
            if kind == "telomer":
                wanted = [("carboxylic", n), ("carboxylic", n + 1), ("carboxylic", n - 1)]
            elif kind == "sulfonyl":
                wanted = [("sulfonic", n), ("carboxylic", n)]
            else:
                continue
            products = [c for key in wanted for c in acids.get(key, [])]
            if not products:
                continue
            f = derive_facts(p["formula"], p["smiles"], name=p["name"], cas=p["all_cas"])
            p.update({"carbons": f.get("carbons"), "chain": n, "kind": kind, "degrades_into": products})
            pres.append(p)
            taken.add(p["cid"])
            taken_cas.update(p["all_cas"])
            if len(pres) >= need["precursors"]:
                break
        enough = len(subs) >= need["substances"] and len(pres) >= need["precursors"]
        if enough or not _capped or max_records >= 20000:   # enough, or PubChem has nothing more to give
            if not enough:
                log(f"PFAS pool: PubChem gave only {len(subs)} usable substances and {len(pres)} precursors")
            break
        max_records *= 4                               # not enough usable compounds: search wider
    pool = {"made": time.strftime("%Y-%m-%dT%H:%M:%S"), "builder": BUILDER, "target": target, "need": need,
            "exhausted": not enough,                   # PubChem had no more: do not search again for this target
            "source": "PubChem fastsubstructure searches (pfas_pool.py)", "queries": {**SUBSTANCE_QUERIES, **PRECURSOR_QUERIES},
            "substances": [_slim(s) for s in subs], "precursors": [_slim(p) for p in pres]}
    os.makedirs(os.path.dirname(POOL_FILE), exist_ok=True)
    json.dump(pool, open(POOL_FILE, "w"), indent=1)
    _seed_cache(subs + pres)
    log(f"PFAS pool: {len(subs)} substances, {len(pres)} precursors -> {POOL_FILE}")
    return pool


def _slim(r):
    keep = ("cid", "name", "cas", "formula", "carbons", "ether", "family", "families", "group", "chain", "kind",
            "degrades_into", "query")
    return {k: r[k] for k in keep if k in r and r[k] is not None}


def _seed_cache(rows):
    """Names and structures into the PubChem cache: the run resolves the pool's names without asking PubChem."""
    cache = pubchem._load_cache()
    for r in rows:
        cache[r["name"].strip().upper()] = {"id": f"pubchem:{r['cid']}", "cas": r["all_cas"]}
        cache[f"FACTS:pubchem:{r['cid']}"] = {"formula": r["formula"], "smiles": r["smiles"]}
    pubchem._save_cache()


def ensure(ops, target, log=print):
    """The stored pool if it is big enough for this run, else a new one from PubChem."""
    need = needed(ops, target)
    try:
        pool = json.load(open(POOL_FILE))
        if pool.get("builder") != BUILDER:
            log("PFAS pool: built by an older version of the code, building it again")
            return build(ops, target, log)
        big_enough = len(pool["substances"]) >= need["substances"] and len(pool["precursors"]) >= need["precursors"]
        if big_enough or (pool.get("exhausted") and pool.get("target", 0) >= target):
            log(f"PFAS pool: {len(pool['substances'])} substances, {len(pool['precursors'])} precursors "
                f"(enough for {target} triples) from {POOL_FILE}")
            return pool
    except (OSError, ValueError, KeyError):
        pass
    return build(ops, target, log)
