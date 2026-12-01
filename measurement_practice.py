"""How real PFAS measurements are taken, for RecordMeasurement (--panels, --priority_substances).

Compared with the PFAS Data Hub (tools/matched_distance.py), generated measurements had two gaps:
  - a real sampling visit analyses a PANEL of substances at once (same site, date, matrix and dataset;
    5.3 per site on average), while each generated measurement was a separate visit (1.6 per site);
  - real measurements concentrate on the substances labs routinely analyse, while generated ones were
    spread evenly over all registered substances.

--panels: when a RecordMeasurement opens a visit, its panel size k is drawn from the per-site counts of
the PDH calibration half; the next k-1 turns are RecordMeasurement too, with the same location,
environment, dataset, year, site name and unit, and a substance not yet in the panel. The schedule still
debits these turns, so the total number of measurements follows the contract's cardinality.

--priority_substances: the substance of a measurement is drawn with a higher weight for the 20 PFAS of
the EU Drinking Water Directive ("Sum of PFAS"), set so that their expected share of measurements is the
share observed in the calibration half (88%). Substances are matched by the CAS number given when they
were registered.

Both read resources/reference/measurement_practice.json (--measurement_practice), computed from the
calibration half only; the evaluation half is never used.
"""
import json
import random
from collections import Counter

import conf
from conf import redis

INTENT = "RecordMeasurement"
SHARED = ("location_id", "environment_id", "dataset_id")
COPIED = ("measurement_year", "measurement_site", "measurement_unit")

_rng = random.Random(conf.args.seed)
_data = None
_visit = None                    # the open panel: {"remaining": n, "ids": {...}, "fields": {...}, "pfas": set()}
stats = Counter()
sizes_drawn = []


def enabled():
    return getattr(conf, "panels", False) or getattr(conf, "priority_substances", False)


def active():
    """Any of the options this module serves (the hooks in the generator run only then)."""
    return enabled() or bool(getattr(conf, "unit_by_matrix", False))


def _load():
    global _data
    if _data is None:
        try:
            _data = json.load(open(conf.measurement_practice))
        except (OSError, ValueError):
            exit(f"--panels/--priority_substances need {conf.measurement_practice} (tools/pdh_to_reference.py)")
    return _data


def forced_intent():
    """RecordMeasurement while a panel still has substances to record, else None."""
    return INTENT if _visit and _visit["remaining"] > 0 else None


def _priority_pick(ids):
    data = _load()
    listed_cas = set(data["priority_cas"].values())
    cas = dict(zip(ids, redis.hmget("measurement_practice:cas", ids)))
    listed = [i for i in ids if (cas[i] or "").strip() in listed_cas]
    m, n, s = len(listed), len(ids), data["priority_share"]
    if 0 < m < n:
        w = s * (n - m) / (m * (1 - s))      # expected share of listed substances = s
        weights = [w if i in listed else 1.0 for i in ids]
    else:
        weights = [1.0] * n
    pick = _rng.choices(ids, weights=weights, k=1)[0]
    stats["priority_picks"] += 1
    stats["priority_listed"] += pick in listed
    return [pick]


def offer(intent, slot, ids):
    """The IDs to offer for this slot of RecordMeasurement, or None to leave the normal sampling alone."""
    if intent != INTENT or not enabled():
        return None
    if _visit and _visit["remaining"] > 0:
        if slot in SHARED and _visit["ids"].get(slot) in ids:
            return [_visit["ids"][slot]]
        if slot == "pfas_id":
            left = [i for i in ids if i not in _visit["pfas"]] or ids
            return _priority_pick(left) if conf.priority_substances else left
    if slot == "pfas_id" and conf.priority_substances:
        return _priority_pick(ids)
    return None


def visit_text(intent):
    """For the witness: the sampling visit this measurement belongs to, so it answers with the same year, site and unit."""
    if intent != INTENT or not (_visit and _visit["remaining"] > 0) or not _visit["fields"]:
        return ""
    f = _visit["fields"]
    parts = [f"{k.replace('measurement_', '')}: {v}" for k, v in f.items()]
    return ("SAME SAMPLING VISIT: this measurement analyses another substance in the same sample as the previous "
            "measurement, so use exactly these values (" + ", ".join(parts) + ") and give the value measured for this "
            "substance.")


def _unit_for_matrix(answer):
    """Contract v7 (unit_by_matrix): a unit that doesn't fit the measurement's matrix becomes the matrix's first unit
    (ng/l for water, ng/g for soil, sediment or biota); a matrix the rule doesn't list (air) is left as it is."""
    name = (redis.hget("measurement_practice:env_name", str(answer.get("environment_id"))) or "").strip().lower()
    unit = str(answer.get("measurement_unit") or "").strip()
    for rule in conf.unit_by_matrix:
        if name in {str(x).strip().lower() for x in rule["matrices"]}:
            if unit not in rule["units"]:
                answer["measurement_unit"] = rule["units"][0]
                stats["units_fixed"] += 1
            return


def apply(intent, answer):
    """Inside a panel, keep the visit's location, environment, dataset, year, site and unit; then (contract v7) the
    unit follows the matrix, last, so a visit opened without a matrix can't pass a wrong unit on."""
    if intent != INTENT:
        return answer
    if _visit and _visit["remaining"] > 0:
        for slot, value in list(_visit["ids"].items()) + list(_visit["fields"].items()):
            if answer.get(slot) != value:
                stats["panel_fields_aligned"] += 1
                answer[slot] = value
    if getattr(conf, "unit_by_matrix", False):
        _unit_for_matrix(answer)
    return answer


def after_turn(intent, answer):
    """Remember registered CAS numbers; open, continue or close the panel."""
    global _visit
    for slot in ("environment", "surrounding_environment"):     # remember each matrix's name, for the unit rule of contract v7
        if answer.get(f"{slot}_id") and answer.get(f"{slot}_name") and intent != INTENT:
            redis.hset("measurement_practice:env_name", str(answer[f"{slot}_id"]), str(answer[f"{slot}_name"]))
    if answer.get("pfas_id") and answer.get("pfas_cas_number") and intent != INTENT:
        redis.hset("measurement_practice:cas", str(answer["pfas_id"]), str(answer["pfas_cas_number"]).strip())
    if intent != INTENT or not getattr(conf, "panels", False):
        return
    if _visit and _visit["remaining"] > 0:
        _visit["remaining"] -= 1
        _visit["pfas"].add(answer.get("pfas_id"))
        stats["panel_measurements"] += 1
        return
    substances = redis.scard("entities:pfas_id")
    k = min(_rng.choice(_load()["panel_sizes"]), max(substances, 1))
    sizes_drawn.append(k)
    stats["panels"] += 1
    stats["panel_measurements"] += 1
    _visit = {"remaining": k - 1,
              "ids": {s: answer[s] for s in SHARED if answer.get(s) not in (None, "None", "")},
              "fields": {f: answer[f] for f in COPIED if answer.get(f) not in (None, "None", "")},
              "pfas": {answer.get("pfas_id")}}


def summary():
    parts = []
    if getattr(conf, "panels", False) and stats["panels"]:
        parts.append(f"panels: {stats['panels']} visits, {stats['panel_measurements']} measurements, "
                     f"mean size drawn {sum(sizes_drawn) / len(sizes_drawn):.1f}, "
                     f"{stats['panel_fields_aligned']} fields aligned to the visit")
    if getattr(conf, "priority_substances", False) and stats["priority_picks"]:
        parts.append(f"priority substances: {stats['priority_listed']}/{stats['priority_picks']} picks on the "
                     f"Drinking Water Directive list (target share {_load()['priority_share']})")
    if getattr(conf, "unit_by_matrix", False):
        parts.append(f"unit by matrix: {stats['units_fixed']} units corrected")
    return "; ".join(parts) or "no measurements yet"
