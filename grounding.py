"""Ground generated substances in PubChem: the facts come from PubChem, not from the model's memory.

Three options, each building on the lookup of a substance's name in PubChem (names, synonyms, acronyms):

--ground_substances  (after the answer: check and correct)
    When the witness registers a substance (RegisterPfasSubstance) or a precursor (AddPrecursor):
      - known compound   -> its CAS number is replaced by PubChem's if the model's is not one of the compound's;
      - unknown name, or compound already registered (under any spelling) -> the answer is rejected and the witness
        is asked again with the reason, at most MAX_RETRIES times; then the last answer is kept ("ungrounded").
--ground_properties  (after the answer: also the derived facts; implies --ground_substances)
    The compound's formula and structure (SMILES) give, through chem_facts.py, the number of carbon atoms, whether
    it is an ether, its PFAS family and its functional group. These overwrite the model's values for
    RegisterPfasSubstance (carbons, ether, family), AddPrecursor (carbons) and AssignFunctionalGroup (group name,
    from the substance the question names).
--substance_candidates [K]  (before the answer: retrieval)
    The witness prompt lists K real compounds, not registered yet, with their PubChem facts, and the witness picks
    one instead of inventing: substances for RegisterPfasSubstance; for AddPrecursor, precursors known to degrade
    into the substance the question names; for AssignFunctionalGroup, the facts of that substance. The pool is
    resources/reference/pfas_candidates.json (common PFAS acronyms and precursor -> products, from the literature);
    names PubChem does not resolve are skipped.

Fluoropolymers (PTFE, PVDF, ...) are not single compounds and PubChem does not resolve them: they come from a short
fixed list. If PubChem cannot be reached, answers pass unchanged ("lookup_failed"), so a network problem never blocks a
run. Every decision is written to grounding.jsonl in the run folder, and the counts go to output.txt.
"""
import json
import os
import random
import re

import conf
from conf import redis
from pubchem import resolve, compound_facts

MAX_RETRIES = 2
SLOTS = {"RegisterPfasSubstance": ("pfas_name", "pfas_cas_number", "pfas_id"),
         "AddPrecursor": ("precursor_name", "precursor_cas_number", "precursor_id")}
ID_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9_-]*\d\b")
CANDIDATES_FILE = os.getenv("CDG_PFAS_CANDIDATES", "./resources/reference/pfas_candidates.json")

stats = {"checked": 0, "cas_corrected": 0, "rejected_unknown": 0, "rejected_duplicate": 0, "rejected_self": 0, "rejected_cas_taken": 0, "cas_blanked": 0,
         "accepted_after_retry": 0, "ungrounded": 0, "lookup_failed": 0,
         "carbons_corrected": 0, "ether_corrected": 0, "family_corrected": 0, "group_corrected": 0,
         "candidate_turns": 0, "candidate_picked": 0}
_candidates = None
_rng = random.Random(conf.args.seed)
_shown = {}                                         # intent -> PubChem ids shown as candidates in the last turn


def _kind(intent):
    return "precursor" if intent == "AddPrecursor" else "substance"


def _ids_in(text):
    return list(dict.fromkeys(ID_RE.findall(text or "")))


def _facts_of_entity(entity_id):
    raw = redis.hget("grounded_facts", str(entity_id))
    return json.loads(raw) if raw else None


def check(intent, answer):
    """(ok, answer, reason). ok=False means: ask the witness again, telling it `reason`."""
    if not isinstance(answer, dict):
        return True, answer, None
    if intent == "AssignFunctionalGroup":
        return True, _fix_group(answer), None
    if intent not in SLOTS:
        return True, answer, None
    name_slot, cas_slot, _ = SLOTS[intent]
    if cas_slot not in answer and "cas_number" in answer:      # the witness used the type's name as the slot's
        answer = {k if k != "cas_number" else cas_slot: v for k, v in answer.items()}
    name = str(answer.get(name_slot) or "").strip()
    if not name:
        return True, answer, None
    stats["checked"] += 1
    try:
        found = resolve(name)
    except OSError as e:
        stats["lookup_failed"] += 1
        _log(intent, name, "lookup_failed", str(e)[:100])
        return True, answer, None
    if found is None:
        stats["rejected_unknown"] += 1
        _log(intent, name, "rejected_unknown", "")
        return False, answer, (f"'{name}' is not a known chemical substance. Answer again with a real, "
                               f"documented PFAS {_kind(intent)}.")
    target = _facts_of_entity(answer.get("pfas_id")) if intent == "AddPrecursor" else None
    if target and target["id"] == found["id"]:
        stats["rejected_self"] += 1
        _log(intent, name, "rejected_self", f"{found['id']} is {answer.get('pfas_id')} itself")
        return False, answer, (f"'{name}' is the substance {answer.get('pfas_id')} ({target['name']}) itself. Answer again "
                               f"with a precursor: a different real compound that degrades into {target['name']}.")
    owner = redis.hget(f"grounded:{intent}", found["id"])
    if owner:
        stats["rejected_duplicate"] += 1
        _log(intent, name, "rejected_duplicate", f"{found['id']} already {owner}")
        return False, answer, (f"'{name}' is already registered (as {owner}). Answer again with a different "
                               f"real PFAS {_kind(intent)} that is not registered yet.")
    given = str(answer.get(cas_slot) or "").strip()
    if found["cas"] and given not in found["cas"]:
        answer = {**answer, cas_slot: found["cas"][0]}
        stats["cas_corrected"] += 1
        _log(intent, name, "cas_corrected", f"{given} -> {found['cas'][0]}")
    cas = str(answer.get(cas_slot) or "").strip()
    holder = redis.hget("cas_owner", cas) if cas else None
    if holder:
        stats["rejected_cas_taken"] += 1
        _log(intent, name, "rejected_cas_taken", f"{cas} already belongs to {holder}")
        return False, answer, (f"The CAS number {cas} already belongs to {holder}: every compound has its own CAS "
                               f"number and each is registered once. Answer again with a different real PFAS "
                               f"{_kind(intent)} that is not registered yet.")
    if getattr(conf, "ground_properties", False):
        answer = _fix_properties(intent, answer, name, found)
    return True, answer, None


def enforce_unique_cas(intent, answer):
    """Last guard, on every accepted answer: a CAS number goes to one entity only. A CAS already held by another
    entity is removed from this answer (the slot is left empty, counted as cas_blanked); a new one is recorded."""
    if not isinstance(answer, dict):
        return answer
    for slot in [s for s in answer if s.endswith("_cas_number")]:
        cas = str(answer.get(slot) or "").strip()
        if not cas or cas in ("None", "null"):
            continue
        entity = str(answer.get(slot[: -len("cas_number")] + "id") or "")
        holder = redis.hget("cas_owner", cas)
        if holder and holder != entity:
            stats["cas_blanked"] += 1
            _log(intent, str(answer.get(slot[: -len("cas_number")] + "name") or ""), "cas_blanked",
                 f"{cas} already belongs to {holder}")
            answer[slot] = None
        else:
            redis.hset("cas_owner", cas, entity)
    return answer


def _fix_properties(intent, answer, name, found):
    try:
        f = compound_facts(found, name)
    except OSError as e:
        _log(intent, name, "lookup_failed", "properties: " + str(e)[:80])
        return answer
    prefix = "pfas_" if intent == "RegisterPfasSubstance" else "precursor_"
    wanted = {prefix + "number_of_carbons": ("carbons", "carbons_corrected")}
    if intent == "RegisterPfasSubstance":
        wanted.update({"pfas_is_ether": ("ether", "ether_corrected"), "pfas_family": ("family", "family_corrected")})
    for slot, (fact, counter) in wanted.items():
        value = f.get(fact)
        if value is None:
            continue
        if fact == "family" and answer.get(slot) in f.get("families", ()):
            continue                                     # a true class, if not the most specific one
        if str(answer.get(slot)).strip().lower() != str(value).lower():
            _log(intent, name, counter, f"{slot}: {answer.get(slot)} -> {value}")
            stats[counter] += 1
            answer = {**answer, slot: str(value) if fact == "carbons" else value}
    return answer


def _fix_group(answer):
    if not getattr(conf, "ground_properties", False):
        return answer
    known = _facts_of_entity(answer.get("pfas_id"))
    group = (known or {}).get("facts", {}).get("group")
    if group and answer.get("functional_group_name") != group:
        _log("AssignFunctionalGroup", known["name"], "group_corrected",
             f"{answer.get('functional_group_name')} -> {group}")
        stats["group_corrected"] += 1
        answer = {**answer, "functional_group_name": group}
    return answer


def register(intent, answer):
    """Remember the compound behind an accepted answer: not registered twice, and its facts for later turns."""
    if intent not in SLOTS or not isinstance(answer, dict):
        return
    name = str(answer.get(SLOTS[intent][0]) or "").strip()
    entity_id = answer.get(SLOTS[intent][2])
    try:
        found = resolve(name) if name else None
        f = compound_facts(found, name) if found else {}
    except OSError:
        return
    if found:
        redis.hset(f"grounded:{intent}", found["id"], str(entity_id))
        redis.hset("grounded_facts", str(entity_id), json.dumps({"name": name, "id": found["id"], "facts": f}))
        if found["id"] in _shown.get(intent, ()):
            stats["candidate_picked"] += 1
        _log(intent, name, "registered", f"{found['id']} as {entity_id}")


# ---------- --substance_candidates: retrieval before the answer ----------

_pool = None                                        # --candidate_pool auto: the pool built by pfas_pool.py


def prepare(target):
    """Before the run (--substance_candidates): with --candidate_pool auto, make sure a PubChem pool big enough for
    `target` triples exists (pfas_pool.py downloads it if not); else the fixed file is used as before."""
    global _pool
    if getattr(conf, "candidate_pool", "auto") == "auto":
        import pfas_pool
        from conf import ops
        try:
            _pool = pfas_pool.ensure(ops, target)
        except OSError as e:
            print(f"PFAS pool: PubChem not reachable ({str(e)[:80]}); using {CANDIDATES_FILE}")
            _pool = None
    return _pool


def precursor_targets():
    """With a PubChem pool: the registered substances (entity ids) that still have an unused precursor in the pool.
    AddPrecursor is offered only for these, and pauses when there are none: many real PFAS (ether acids, phosphonic
    acids...) have no documented precursor, and asking for one only makes the witness invent it. None = no limit."""
    if _pool is None:
        return None
    free = set()
    for e in _pool["precursors"]:
        if redis.hget("grounded:AddPrecursor", f"pubchem:{e['cid']}") or redis.hget("cas_owner", e["cas"]):
            continue
        free.update(f"pubchem:{c}" for c in e.get("degrades_into", []))
    return {entity for compound, entity in redis.hgetall("grounded:RegisterPfasSubstance").items() if compound in free}


def substances_left():
    """With a PubChem pool: how many of its substances are not registered yet (None = no pool). When none is left,
    RegisterPfasSubstance pauses instead of making the witness invent one (like a closed list of countries)."""
    if _pool is None:
        return None
    return sum(1 for e in _pool["substances"]
               if not redis.hget("grounded:RegisterPfasSubstance", f"pubchem:{e['cid']}")
               and not redis.hget("cas_owner", e["cas"]))


def _pool_lines(intent, question, k):
    by_cid = {s["cid"]: s for s in _pool["substances"]}
    if intent == "RegisterPfasSubstance":
        entries, targets = list(_pool["substances"]), None
    else:
        targets = {(_facts_of_entity(e) or {}).get("id") for e in _ids_in(question)} - {None}
        entries = list(_pool["precursors"])
    _rng.shuffle(entries)
    lines, shown = [], set()
    for e in entries:
        if len(lines) >= k:
            break
        pid = f"pubchem:{e['cid']}"
        if redis.hget(f"grounded:{intent}", pid) or redis.hget("cas_owner", e["cas"]):
            continue
        if targets and not {f"pubchem:{c}" for c in e.get("degrades_into", [])} & targets:
            continue
        if intent == "AddPrecursor":
            products = ", ".join(by_cid[c]["name"] for c in e.get("degrades_into", []) if c in by_cid)
            line = f"{e['name']}: CAS {e['cas']}, {e['carbons']} carbon atoms, degrades into {products}"
        else:
            line = (f"{e['name']}: CAS {e['cas']}, {e['carbons']} carbon atoms, family {e.get('family')}, "
                    f"ether {e.get('ether')}")
        lines.append(line)
        shown.add(pid)
    return lines, shown, targets


def _load_candidates():
    global _candidates
    if _candidates is None:
        try:
            _candidates = json.load(open(CANDIDATES_FILE))
        except (OSError, ValueError):
            _candidates = {"substances": [], "precursors": {}}
    return _candidates


def _describe(name, found, f):
    parts = [f"CAS {found['cas'][0]}" if found.get("cas") else None,
             f"{f['carbons']} carbon atoms" if f.get("carbons") else None,
             f"family {f['family']}" if f.get("family") else None,
             f"ether {f['ether']}" if f.get("ether") else None]
    return f"{name}: " + ", ".join(p for p in parts if p)


def candidates_text(intent, question, k):
    """Lines for the witness prompt: real compounds with their PubChem facts (empty when nothing applies)."""
    pool = _load_candidates()
    try:
        if intent == "AssignFunctionalGroup":
            lines = []
            for eid in _ids_in(question):
                known = _facts_of_entity(eid)
                if known and known["facts"].get("group"):
                    lines.append(f"{eid} is {known['name']}; its functional group (from its structure) is "
                                 f"'{known['facts']['group']}'")
            return lines
        if _pool is not None and intent in ("RegisterPfasSubstance", "AddPrecursor"):
            lines, shown, targets = _pool_lines(intent, question, k)
            _shown[intent] = shown
            if not lines and intent == "AddPrecursor" and targets:
                lines = ["(no precursor of this substance in the list: name a real, documented precursor that degrades into it)"]
            if lines:
                stats["candidate_turns"] += 1
            return lines
        if intent == "RegisterPfasSubstance":
            names = list(pool.get("substances", []))
            targets = None
        elif intent == "AddPrecursor":
            targets = {(_facts_of_entity(e) or {}).get("id") for e in _ids_in(question)} - {None}
            names = list(pool.get("precursors", {}))
        else:
            return []
        _rng.shuffle(names)
        lines, shown = [], set()
        for name in names:
            if len(lines) >= k:
                break
            found = resolve(name)
            if not found or redis.hget(f"grounded:{intent}", found["id"]):
                continue
            products = pool["precursors"][name] if intent == "AddPrecursor" else []
            if targets:
                product_ids = {(resolve(p) or {}).get("id") for p in products}
                if not product_ids & targets:
                    continue
            f = compound_facts(found, name)
            if intent == "AddPrecursor":
                f = {"carbons": f.get("carbons")}
            line = _describe(name, found, f)
            if products:
                line += ", degrades into " + ", ".join(products)
            lines.append(line)
            shown.add(found["id"])
        _shown[intent] = shown
        if not lines and intent == "AddPrecursor" and targets:
            lines = ["(no precursor of this substance in the list: name a real, documented precursor that degrades into it)"]
        if lines:
            stats["candidate_turns"] += 1
        return lines
    except OSError as e:
        stats["lookup_failed"] += 1
        _log(intent, "", "lookup_failed", "candidates: " + str(e)[:80])
        return []


def _log(intent, name, decision, detail):
    try:
        with open(os.path.join(os.path.dirname(conf.output_file_name), "grounding.jsonl"), "a") as f:
            f.write(json.dumps({"intent": intent, "name": name, "decision": decision, "detail": detail}) + "\n")
    except (OSError, AttributeError):
        pass


def summary():
    return ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in stats.items())
