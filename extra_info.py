"""--extra_info: let the witness add, unasked, attributes the contract allows ("fine, thanks, and ...").

An extra slot is accepted when:
  - it is not a slot of the current intent, but it is the object of a triple template of another intent (the donor)
    whose subject is an entity id present in the answer (pfas_concern_level, about the pfas_id of the question,
    comes from RegisterPfasSubstance's [pfas_id, ontopfas:concernLevel, pfas_concern_level]);
  - the object is a value, not another entity (links between entities stay with their intents), and not one that
    identifies the entity (name, title, CAS number, coordinates: those are given when it is created);
  - the value fits the slot's type (enum options, pattern, int, float);
  - it does not contradict what is already known about that entity (same attribute, different value -> rejected;
    same value -> ignored as a repetition).
With --ground_properties, a substance's carbons, ether and family are replaced by PubChem's.
Accepted extras are written to triples.json as "+<DonorIntent>: {subject_slot: id, slot: value}" lines, which the
RDF parser maps through the donor's templates; every other extra slot is dropped and counted as a dictionary
hallucination, as before. Counts go to output.txt ("Extra information").
"""
import re

import conf
from conf import ops, redis

BASIC = {"int", "float", "str", "bool", "date"}
IDENTITY = ("_name", "_title", "_cas_number", "_latitude", "_longitude")   # given when the entity is created: not extras
stats = {"offered_turns": 0, "accepted": 0, "repeated": 0, "rejected_conflict": 0, "rejected_type": 0,
         "rejected_unknown": 0}
_index = None
PUBCHEM_FACTS = {"pfas_number_of_carbons": "carbons", "pfas_is_ether": "ether", "pfas_family": "family",
                 "precursor_number_of_carbons": "carbons"}


def _templates():
    """object slot -> [(donor intent, subject slot, type name)] for value triples (object not an entity id)."""
    global _index
    if _index is None:
        _index = {}
        for donor, d in ops.items():
            slots = {**d["preconditions"]["slots"], **d["postconditions"]["slots"]}
            for s, p, o in d["postconditions"]["triples"]:
                if o in slots and not o.endswith("_id") and s.endswith("_id"):
                    _index.setdefault(o, []).append((donor, s, slots[o]))
    return _index


def allowed(intent):
    """extra slot -> (donor intent, subject slot, type name) for the entities this intent's answers carry."""
    own = {**ops[intent]["preconditions"]["slots"], **ops[intent]["postconditions"]["slots"]}
    ids = {s for s in own if s.endswith("_id")}
    out = {}
    for slot, uses in _templates().items():
        if slot in own or slot.endswith(IDENTITY):
            continue
        for donor, subject, kind in uses:
            if subject in ids:
                out[slot] = (donor, subject, kind)
                break
    return out


def _describe_type(kind):
    t = conf.types.get(kind, {})
    if t.get("options"):
        return "one of " + ", ".join(map(str, t["options"]))
    return kind if kind in BASIC else (t.get("type") or "text")


def prompt_lines(intent):
    lines = [f"{slot} (about {subject}): {_describe_type(kind)}" for slot, (_, subject, kind) in sorted(allowed(intent).items())]
    if lines:
        stats["offered_turns"] += 1
    return lines


def _valid(value, kind):
    t = conf.types.get(kind, {})
    base = kind if kind in BASIC else t.get("type", "str")
    text = str(value).strip()
    if t.get("options"):
        return any(text.lower() == str(o).lower() for o in t["options"])
    if t.get("pattern") and not re.match(t["pattern"], text):
        return False
    if base == "int":
        return re.fullmatch(r"-?\d+", text) is not None
    if base == "float":
        try:
            float(text)
            return True
        except ValueError:
            return False
    return bool(text)


def _key(subject, value):
    return f"attr:{subject}:{value}"


def record(intent, answer):
    """Remember the value attributes an answer gives to its entities (to detect contradictions later)."""
    for s, p, o in ops[intent]["postconditions"]["triples"]:
        if not o.endswith("_id") and answer.get(s) not in (None, "None") and answer.get(o) not in (None, "None"):
            redis.hsetnx(_key(s, answer[s]), o, str(answer[o]))


def split(intent, answer, log=print):
    """(answer without extra slots, [(donor, data)] accepted extras, number of dropped extra slots)."""
    own = set(ops[intent]["preconditions"]["slots"]) | set(ops[intent]["postconditions"]["slots"])
    extras = {k: v for k, v in answer.items() if k not in own}
    if not extras:
        return answer, [], 0
    rules = allowed(intent)
    kept = {k: v for k, v in answer.items() if k in own}
    accepted, dropped = {}, 0
    for slot, value in extras.items():
        if value in (None, "None", ""):
            continue
        if slot not in rules:
            stats["rejected_unknown"] += 1; dropped += 1
            continue
        donor, subject, kind = rules[slot]
        entity = kept.get(subject)
        if entity in (None, "None"):
            stats["rejected_unknown"] += 1; dropped += 1
            continue
        if getattr(conf, "ground_properties", False) and slot in PUBCHEM_FACTS:
            import grounding
            known = grounding._facts_of_entity(entity)
            fact = (known or {}).get("facts", {}).get(PUBCHEM_FACTS[slot])
            if fact is not None:
                value = str(fact)
        if not _valid(value, kind):
            stats["rejected_type"] += 1; dropped += 1
            continue
        before = redis.hget(_key(subject, entity), slot)
        if before is not None:
            if before.lower() == str(value).strip().lower():
                stats["repeated"] += 1
            else:
                stats["rejected_conflict"] += 1; dropped += 1
                log(f"extra {slot}={value} for {entity} contradicts {before}")
            continue
        accepted.setdefault((donor, subject, entity), {})[slot] = value
        stats["accepted"] += 1
    lines = []
    for (donor, subject, entity), slots in accepted.items():
        lines.append((donor, {subject: entity, **slots}))
        for slot, value in slots.items():
            redis.hsetnx(_key(subject, entity), slot, str(value))
    return kept, lines, dropped


def summary():
    return ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in stats.items())
