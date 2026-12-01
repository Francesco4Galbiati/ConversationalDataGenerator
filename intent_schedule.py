"""Code-driven intent selection (--intent_selection schedule).

By default the querent model chooses each turn's intent, and in practice it rotates through all
intents almost evenly, ignoring the contract's cardinalities. In schedule mode the generator
chooses the intent and the querent only has to phrase the question for it.

Each turn, the eligible intents are the ones whose precondition slots all have at least one
entity in Redis (the same condition the querent prompt states). Among them, the intent is
picked by smooth weighted round-robin on the cardinalities: every eligible intent gains its
weight, the one with the highest total is chosen and pays back the sum of eligible weights.
Over many turns each intent's share converges to its weight / sum of weights, picks are
spread out instead of coming in bursts, an intent that is not yet eligible does not pile up
credit (so it cannot flood the dialogue once it becomes eligible), and the choice is
deterministic, so a run can be reproduced.

With --intent_selection markov the choice also follows the thread of the conversation (see the end of the file).

With --unique_slots (e.g. country_name), an intent that creates a value of such a slot stops being
eligible once every option of its closed list is used, so it never has to repeat or invent one.
"""
import json
import os
import random
from collections import Counter

import conf
from conf import ops, redis, types
import measurement_practice

_credit = {intent: 0 for intent in ops}
picked = Counter()


def weight(intent):
    value = ops[intent]["preconditions"].get("cardinality") or 0
    return value if value > 0 else 0


def remaining_options(slot, suffix=""):
    """For a --unique_slots slot with a closed list of options: the options not used yet, else None."""
    if slot not in conf.unique_slots:
        return None
    for i in ops:
        kind = ops[i]["postconditions"]["slots"].get(slot)
        if kind and types.get(kind, {}).get("options"):
            used = {str(v).strip().lower() for v in redis.smembers(f"entities:{slot}{suffix}")}
            return [o for o in types[kind]["options"] if str(o).strip().lower() not in used]
    return None


def exhausted(intent, suffix=""):
    """True when the intent would have to repeat a value of a unique slot: every option is already used."""
    return any(remaining_options(slot, suffix) == [] for slot in ops[intent]["postconditions"]["slots"])


def _paused(intent):
    """With a PubChem pool (--substance_candidates): AddPrecursor waits while no registered substance has a real
    precursor left, and RegisterPfasSubstance stops when every substance of the pool is registered."""
    if intent not in ("AddPrecursor", "RegisterPfasSubstance") or not getattr(conf, "substance_candidates", 0):
        return False
    import grounding
    if intent == "RegisterPfasSubstance":
        left = grounding.substances_left()
        return left is not None and left == 0
    targets = grounding.precursor_targets()
    return targets is not None and not targets


def eligible(suffix=""):
    return [i for i in ops
            if weight(i) > 0 and not exhausted(i, suffix) and not _paused(i)
            and all(redis.scard(f"entities:{slot}{suffix}") > 0 for slot in ops[i]["preconditions"]["slots"])]


def next_intent(suffix=""):
    candidates = eligible(suffix)
    if not candidates:
        raise RuntimeError("No intent is eligible: some intent with no preconditions needs cardinality > 0")
    forced = measurement_practice.forced_intent() if not suffix else None
    if forced not in candidates:
        forced = None
    if conf.intent_selection == "markov":
        global _prev
        chosen = forced or _markov_next(candidates, suffix)
        _prev = chosen
        picked[chosen] += 1
        return chosen
    for intent in candidates:
        _credit[intent] += weight(intent)
    chosen = forced or max(candidates, key=lambda i: (_credit[i], weight(i)))   # ties: heavier intent, then contract order
    _credit[chosen] -= sum(weight(i) for i in candidates)
    picked[chosen] += 1
    return chosen


# ---------- --intent_selection markov: follow the thread of the conversation ----------
# The next intent depends on the previous one, with probabilities learned offline by tools/learn_intent_chain.py
# (the LLM, asked once per intent, which questions naturally come next). The contract's cardinalities still decide
# how much of each intent: each eligible intent's probability is multiplied by (target / current count) ** beta, where
# target = its share of the cardinalities x turns so far, so an intent the thread neglects is pulled back in.
# At the start of each conversation the previous intent is forgotten and the chain's opening probabilities apply.
_prev = None
_chain = None
_rng = random.Random(conf.args.seed)
EPS = 0.01                      # every eligible intent stays possible, even if the chain gives it 0


def _load_chain():
    global _chain
    if _chain is None:
        path = conf.intent_chain or os.path.join(
            "resources/reference", f"intent_chain_{os.path.splitext(os.path.basename(conf.contract_file))[0]}.json")
        try:
            _chain = json.load(open(path))["transitions"]
        except (OSError, ValueError, KeyError):
            exit(f"--intent_selection markov needs the chain {path}: make it with tools/learn_intent_chain.py")
    return _chain


def start_conversation():
    global _prev
    _prev = None


def _markov_next(candidates, suffix=""):
    """Draw the next intent from the chain's row for the previous one, corrected towards the contract's proportions.
    An intent that would unlock a blocked one (PublishDataset creates the first dataset, which RecordMeasurement
    needs) also carries the backlog of what it unlocks, so a light intent the thread rarely visits does not hold
    back a heavy one for a hundred turns."""
    global _prev
    row = _load_chain().get(_prev or "__start__", {})
    total = sum(weight(i) for i in ops) or 1
    n = sum(picked.values())
    target = {i: weight(i) / total * (n + 1) for i in ops}
    missing = {d: {s for s in ops[d]["preconditions"]["slots"] if redis.scard(f"entities:{s}{suffix}") == 0}
               for d in ops if weight(d) > 0 and d not in candidates}
    scores = []
    for i in candidates:
        makes = set(ops[i]["postconditions"]["slots"])
        backlog = sum(max(target[d] - picked[d], 0) for d, miss in missing.items() if miss and miss & makes)
        scores.append((row.get(i, 0) + EPS) * ((target[i] + backlog) / (picked[i] + 1)) ** conf.markov_beta)
    chosen = _rng.choices(candidates, weights=scores, k=1)[0]
    _prev = chosen
    return chosen
