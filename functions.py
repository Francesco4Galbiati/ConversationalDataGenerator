import json
import random
import re
import conf
from conf import ops, hallucinations, redis
import measurement_practice

_rng = random.Random(getattr(conf, "args", None) and conf.args.seed)


def usage_key(mode, intent, slot):
    """Redis hash counting how many times each id was used for this intent and slot: in the whole run, or in the
    current conversation with --preferential_scope conversation."""
    if mode == "one_to_one" and getattr(conf, "preferential_scope", "global") == "conversation":
        return f"precondition_usage:{mode}:c{conf.conversation_index}:{intent}:{slot}"
    return f"precondition_usage:{mode}:{intent}:{slot}"


def _total_usage(slot, ids, mode):
    """How many times each ID was used as a precondition for this slot, summed over all intents."""
    totals = [0] * len(ids)
    for intent in ops:
        if slot in ops[intent]["preconditions"]["slots"]:
            counts = redis.hmget(usage_key(mode, intent, slot), ids)
            totals = [t + int(c or 0) for t, c in zip(totals, counts)]
    return totals


def _preferential_rule(intent, slot):
    """(alpha, counted within the intent only) if preferential sampling applies to this intent and slot, else None."""
    rules = conf.preferential_slots
    if rules is None:
        return conf.preferential_alpha, False
    if f"{intent}.{slot}" in rules:
        return rules[f"{intent}.{slot}"], True
    if slot in rules:
        return rules[slot], False
    return None


def least_used_precondition_ids(intents, *, mode="one_to_one"):
    """Return the eligible IDs to offer, separately for each intent and slot.

    Default (--precondition_sampling least_used): the IDs tied for the lowest usage count of that intent
    and slot, which spreads usage evenly. With --precondition_sampling preferential (one-to-one only):
    one ID drawn with probability (uses + 1) ** alpha, uses summed over all intents for that slot, so
    entities that already have many links tend to get more (preferential attachment) and the
    distributions become skewed like real data instead of flat. --preferential_slots limits this to
    some slots (e.g. country_id dataset_id); the other slots keep least_used. An entry Intent.slot
    (e.g. RecordMeasurement.pfas_id) applies only inside that intent and counts uses within it only,
    and an entry may carry its own alpha (country_id=0.75)."""
    preferential = getattr(conf, "precondition_sampling", "least_used") == "preferential" and mode == "one_to_one"
    suffix = ":idx0" if mode == "many_to_many" else ""
    eligible = {}
    offered = {}
    for intent in intents:
        offered[intent] = {}
        for slot in ops[intent]["preconditions"]["slots"]:
            if slot not in eligible:
                eligible[slot] = sorted(redis.smembers(f"entities:{slot}{suffix}"))
            ids = eligible[slot]
            if intent == "AddPrecursor" and slot == "pfas_id" and getattr(conf, "substance_candidates", 0):
                import grounding
                targets = grounding.precursor_targets()     # only substances with a real precursor left
                if targets is not None:
                    ids = [i for i in ids if i in targets]
            if not ids:
                offered[intent][slot] = []
                continue
            practice = measurement_practice.offer(intent, slot, ids) if mode == "one_to_one" else None
            if practice is not None:
                if len(practice) == 1 or slot != "pfas_id":
                    offered[intent][slot] = practice    # the panel's visit, or a priority-weighted substance
                    continue
                ids = practice                          # substances not yet in the panel
            focus = conf.thread_ids.get(slot) if getattr(conf, "intent_selection", "") == "markov" else None
            if focus in ids and _rng.random() < conf.thread_focus:
                offered[intent][slot] = [focus]          # follow the thread: the entity of the previous turn
                continue
            if preferential:
                rule = _preferential_rule(intent, slot)
                if rule is not None:
                    alpha, within_intent = rule
                    if within_intent:
                        uses = [int(c or 0) for c in redis.hmget(usage_key(mode, intent, slot), ids)]
                    else:
                        uses = _total_usage(slot, ids, mode)
                    offered[intent][slot] = _rng.choices(ids, weights=[(u + 1) ** alpha for u in uses], k=1)
                    continue
            key = f"precondition_usage:{mode}:{intent}:{slot}"
            counts = [int(count or 0) for count in redis.hmget(key, ids)]
            minimum = min(counts)
            offered[intent][slot] = [entity for entity, count in zip(ids, counts) if count == minimum]
    return offered

def _next_id(v):
    """ACT009 -> ACT010, PFS099 -> PFS100: increment the trailing number, keep its width."""
    m = re.match(r'^(.*?)(\d+)$', v)
    return m.group(1) + str(int(m.group(2)) + 1).zfill(len(m.group(2)))

def replace_ids(slots, intent, abox):
    """Make every NEW id (postcondition id slot) unique within this world (abox).
    Ids of precondition slots refer to existing entities and are left unchanged.
    All ids seen are recorded in the Redis set abox:<abox>:ids."""
    key = f"abox:{abox}:ids"
    pre = ops[intent]['preconditions']['slots']
    for k in list(slots):
        if '_id' not in k:
            continue
        v = slots[k]
        if v is None:
            v = ''.join([x.capitalize() for x in k.split("_")[:-1]]) + '001'
            hallucinations['missing_slot'] += 1
        v = str(v)
        if re.search(r'\d+$', v) is None:
            continue
        if k not in pre and redis.sismember(key, v):
            while redis.sismember(key, v):
                v = _next_id(v)
            slots[k] = v
        redis.sadd(key, v)

    return slots

def write_answer(intent, answer, answerer_id=None):
    """Append one turn to the output file, after ids have been corrected.
    answerer_id is None for single-witness modes (triples.json), else the witness index (triples_<i>.json)."""
    path = conf.triples_file if answerer_id is None else conf.triples_files[int(answerer_id)]
    with open(path, 'a') as f:
        f.write(f'{intent}: ' + json.dumps(answer) + '\n')

def camel_to_snake(name):
    s1 = re.sub('(.)([A-Z][a-z]+)', r'\1_\2', name)
    return re.sub('([a-z0-9])([A-Z])', r'\1_\2', s1).lower()

def dict_keys_to_snake(d):
    return {camel_to_snake(k): v for k, v in d.items()}

DESCRIPTIVE = ("_name", "_title", "_latitude", "_longitude", "_cas_number")


def remember_entities(answer, intent, answerer_id=''):
    """--entity_context: store a short description of every entity the answer creates (its name, title,
    coordinates, CAS) and the existing entities it is attached to, e.g. a city and its country."""
    post = ops[intent]["postconditions"]["slots"]
    parents = {k: v for k, v in answer.items()
               if k in ops[intent]["preconditions"]["slots"] and k.endswith("_id") and v not in (None, "None")}
    for slot in post:
        if not slot.endswith("_id") or answer.get(slot) in (None, "None"):
            continue
        prefix = slot[:-3] + "_"
        fields = {k: str(v)[:80] for k, v in answer.items()
                  if k.startswith(prefix) and k in post and k.endswith(DESCRIPTIVE) and v not in (None, "None")}
        info = {"kind": slot[:-3], "fields": fields, "in": parents}
        redis.hset(f"entity_info{answerer_id}", str(answer[slot]), json.dumps(info))


def describe_entities(text, answerer_id=''):
    """Lines describing the existing entities whose IDs appear in text, one level of parents included."""
    ids = list(dict.fromkeys(re.findall(r"\b[A-Za-z][A-Za-z0-9_-]*\d\b", text or "")))
    if not ids:
        return []
    found = dict(zip(ids, redis.hmget(f"entity_info{answerer_id}", ids)))
    def short(entity, raw):
        info = json.loads(raw)
        f = ", ".join(f"{k.split('_', 1)[-1] if k.startswith(info['kind'] + '_') else k}={v}" for k, v in info["fields"].items())
        return info, f"{entity} ({info['kind']}{': ' + f if f else ''})"
    lines = []
    for entity, raw in found.items():
        if not raw:
            continue
        info, line = short(entity, raw)
        parent_text = []
        for pid in info["in"].values():
            praw = redis.hget(f"entity_info{answerer_id}", str(pid))
            if praw:
                parent_text.append(short(pid, praw)[1])
        lines.append(line + (", in " + "; ".join(parent_text) if parent_text else ""))
    return lines


def update_world_state(answer, intent, answerer_id=''):
    intent_def = ops[intent]
    if getattr(conf, "entity_context", False):
        remember_entities(answer, intent, answerer_id)

    # 1. Save entities (unchanged)
    for slot in intent_def['postconditions']['slots']:
        val = answer.get(slot)
        if val not in [None, 'None']:
            redis.sadd(f"entities:{slot}{answerer_id}", val)

    # 2. Save ONLY teacherOf triples
    for triple in intent_def['postconditions'].get('triples', []):
        s, p, o = triple

        if p != "likes" and p != "dislikes":
            continue

        # resolve subject (must be an ID slot)
        s_val = answer.get(s) if s.endswith('_id') else s

        # resolve object
        o_val = answer.get(o) if isinstance(o, str) and o.endswith('_id') else o

        if s_val in [None, 'None'] or o_val in [None, 'None']:
            continue

        redis.sadd(f"{p}{answerer_id}", f"{s_val}|{o_val}")

def parse_rdf_triples(rdf_text):
    """
    Parses N-Triples like:
    <s> <p> <o> .
    Returns list of (s, p, o)
    """
    triples = []
    
    lines = rdf_text.strip().splitlines()
    for line in lines:
        line = line.strip()
        if not line or not line.endswith('.'):
            continue
        
        # basic N-triples parsing
        match = re.match(r'<([^>]*)>\s+<([^>]*)>\s+(.*)\s+\.', line)
        if not match:
            continue
        
        s = match.group(1)
        p = match.group(2)
        o_raw = match.group(3).strip()

        # object can be URI or literal
        if o_raw.startswith('<'):
            o = o_raw.strip('<>')
        else:
            # literal
            o = o_raw.strip('"')

        triples.append((s, p, o))
    
    return triples

def update_world_state_rdf(rdf_text, intent, answerer_id=''):
    triples = parse_rdf_triples(rdf_text)
    intent_triples = ops[intent]['postconditions']['triples']

    # slot → collected values
    slot_values = {}

    for (s, p, o) in triples:
        for (s_slot, pred, o_slot) in intent_triples:
            
            # match predicate
            if p != pred:
                continue

            # resolve subject slot
            if s_slot.endswith('_id'):
                slot_values.setdefault(s_slot, set()).add(s)

            # resolve object slot
            if isinstance(o_slot, str) and o_slot.endswith('_id'):
                slot_values.setdefault(o_slot, set()).add(o)

            elif isinstance(o_slot, str) and not o_slot.endswith('_id'):
                # literal slot (e.g. name)
                slot_values.setdefault(o_slot, set()).add(o)

    # store in redis (same logic as before)
    for slot, values in slot_values.items():
        if any(x in slot for x in conf.repeatable_terms):
            continue

        for val in values:
            if val not in [None, 'None']:
                redis.sadd(f"entities:{slot}{answerer_id}", val)
