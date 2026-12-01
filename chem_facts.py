"""Facts about a PFAS derived from its PubChem structure (molecular formula + SMILES), with no chemistry library.

Used by grounding.py for --ground_properties (overwrite the model's values) and --substance_candidates (show the
witness real facts before it answers), and by tools/check_substance_facts.py (measure how often the model is right).

    facts("C8HF15O2", "C(=O)(C(C(...)(F)F)(F)F)O", name="PFOA", cas=["335-67-1"])
    -> {'carbons': 8, 'ether': 'no', 'family': 'ontopfas:Pfoa', 'group': 'carboxylic acid', 'polyfluoro': False}

The small SMILES reader below handles what PFAS structures use: organic-subset and bracket atoms, branches, ring
closures and bond symbols. Hydrogens are implicit (default valences) or given in brackets.
"""
import re

ORGANIC = ("Cl", "Br", "B", "C", "N", "O", "P", "S", "F", "I", "b", "c", "n", "o", "p", "s")
VALENCE = {"B": (3,), "C": (4,), "N": (3, 5), "O": (2,), "P": (3, 5), "S": (2, 4, 6), "F": (1,), "Cl": (1,), "Br": (1,), "I": (1,)}
BOND = {"-": 1, "=": 2, "#": 3, "$": 4, ":": 1.5, "/": 1, "\\": 1}
PFOA_CAS, PFOS_CAS = "335-67-1", "1763-23-1"


def parse_smiles(smiles):
    """atoms: list of dicts {el, h (explicit H or None), charge}; bonds: {(i, j): order}."""
    atoms, bonds, stack, rings = [], {}, [], {}
    prev, order, i = None, None, 0
    while i < len(smiles):
        ch = smiles[i]
        if ch == "[":
            j = smiles.index("]", i)
            m = re.match(r"(\d*)([A-Z][a-z]?|[a-z][a-z]?|\*)(@*)(H\d*)?([+-]+\d*)?", smiles[i + 1:j])
            el = m.group(2).capitalize() if m.group(2).islower() else m.group(2)
            h = 0 if not m.group(4) else int(m.group(4)[1:] or 1)
            c = m.group(5) or ""
            charge = (int(c[1:]) if c[1:].isdigit() else len(c)) * (-1 if c.startswith("-") else 1) if c else 0
            atoms.append({"el": el, "h": h, "charge": charge})
            i = j + 1
        elif smiles.startswith(ORGANIC, i):
            sym = next(s for s in ORGANIC if smiles.startswith(s, i))
            atoms.append({"el": sym.capitalize() if sym.islower() else sym, "h": None, "charge": 0, "arom": sym.islower()})
            i += len(sym)
        elif ch == "(":
            stack.append(prev); i += 1; continue
        elif ch == ")":
            prev = stack.pop(); i += 1; continue
        elif ch in BOND:
            order = BOND[ch]; i += 1; continue
        elif ch.isdigit() or ch == "%":
            num = smiles[i + 1:i + 3] if ch == "%" else ch
            i += 3 if ch == "%" else 1
            if num in rings:
                other, o2 = rings.pop(num)
                bonds[(other, prev)] = order or o2 or 1
            else:
                rings[num] = (prev, order)
            order = None
            continue
        elif ch == ".":
            prev, order = None, None; i += 1; continue
        else:
            i += 1; continue
        new = len(atoms) - 1
        if prev is not None:
            bonds[(prev, new)] = order or (1.5 if atoms[prev].get("arom") and atoms[new].get("arom") else 1)
        prev, order = new, None
    for k, a in enumerate(atoms):          # implicit hydrogens for organic-subset atoms
        if a["h"] is None:
            used = sum(o for (x, y), o in bonds.items() if k in (x, y))
            vals = [v for v in VALENCE.get(a["el"], (0,)) if v >= used]
            a["h"] = int(round(vals[0] - used)) if vals else 0
    return atoms, bonds


def _neighbors(k, bonds):
    return [(y if x == k else x, o) for (x, y), o in bonds.items() if k in (x, y)]


def carbons_from_formula(formula):
    """'C8HF15O2' -> 8 (Cl, Ca... are not carbon)."""
    return sum(int(n or 1) for n in re.findall(r"C(?![a-z])(\d*)", formula or "")) if formula else None


def groups(atoms, bonds):
    """Functional groups present, as the contract names them, plus 'ether' and 'C-H' flags."""
    el = lambda k: atoms[k]["el"]
    def acid_oxygen(k):                    # -OH or -O(-)
        return el(k) == "O" and (atoms[k]["h"] >= 1 or atoms[k]["charge"] < 0) and len(_neighbors(k, bonds)) == 1
    def carbonyl(k):
        return any(el(n) == "O" and o == 2 for n, o in _neighbors(k, bonds))
    found = set()
    for k, a in enumerate(atoms):
        nb = _neighbors(k, bonds)
        if a["el"] == "C" and a["h"] > 0:
            found.add("C-H")
        if a["el"] == "C" and carbonyl(k) and any(acid_oxygen(n) for n, o in nb if o == 1):
            found.add("carboxylic acid")
        if a["el"] == "S" and sum(1 for n, o in nb if el(n) == "O" and o == 2) == 2:
            if any(acid_oxygen(n) for n, o in nb if o == 1):
                found.add("sulfonic acid")
            for n, o in nb:
                if el(n) == "N":
                    found.add("sulfonamide")
                    for c1, _ in _neighbors(n, bonds):            # N-C-C-OH: sulfonamidoethanol
                        if el(c1) == "C":
                            for c2, _ in _neighbors(c1, bonds):
                                if c2 != n and el(c2) == "C" and any(acid_oxygen(x) and el(x) == "O" for x, _ in _neighbors(c2, bonds)):
                                    found.add("sulfonamidoethanol")
        if a["el"] == "P" and any(el(n) == "C" for n, _ in nb) and sum(1 for n, o in nb if acid_oxygen(n)) >= 2:
            found.add("phosphonic acid")
        if a["el"] == "O" and a["h"] >= 1 and len(nb) == 1 and el(nb[0][0]) == "C" and not carbonyl(nb[0][0]):
            found.add("alcohol")
        if (a["el"] == "O" and a["charge"] == 0 and len(nb) == 2 and all(el(n) == "C" and o == 1 for n, o in nb)
                and not any(carbonyl(n) for n, _ in nb)):
            found.add("ether")
    return found


GROUP_ORDER = ["ether carboxylic acid", "carboxylic acid", "sulfonic acid", "sulfonamidoethanol", "sulfonamide",
               "phosphonic acid", "alcohol"]


def facts(formula, smiles, name="", cas=(), polymer=False):
    """Derived facts, or {} when there is no structure. family follows the contract's pfas_family options."""
    if polymer:
        ether = "yes" if name.upper() in ("PFPE", "PFA") else "no"
        return {"carbons": None, "ether": ether, "family": "ontopfas:PolymerPfas", "families": ["ontopfas:PolymerPfas"],
                "group": None, "polyfluoro": False}
    if not smiles:
        return {"carbons": carbons_from_formula(formula)} if formula else {}
    atoms, bonds = parse_smiles(smiles)
    g = groups(atoms, bonds)
    if "carboxylic acid" in g and "ether" in g:
        g.add("ether carboxylic acid")
    group = next((x for x in GROUP_ORDER if x in g), None)
    poly = "C-H" in g
    # family: the most specific class (written when the model's is wrong); families: every class that is true of the
    # compound in OntoPFAS (Pfoa is a Pfca; CHEBI_172406 = some chain carbon not fully fluorinated; a precursor
    # transforms into a PFAA), so a true but different choice of the model is kept
    if PFOA_CAS in cas:
        family, families = "ontopfas:Pfoa", {"ontopfas:Pfoa", "ontopfas:Pfca"}
    elif PFOS_CAS in cas:
        family, families = "ontopfas:Pfos", {"ontopfas:Pfos", "ontopfas:Pfsa"}
    elif poly:
        family, families = "obo:CHEBI_172406", {"obo:CHEBI_172406", "ontopfas:PfasPrecursor"}
    elif "carboxylic acid" in g:
        family, families = "ontopfas:Pfca", {"ontopfas:Pfca"}
    elif "sulfonic acid" in g:
        family, families = "ontopfas:Pfsa", {"ontopfas:Pfsa"}
    elif group in ("sulfonamide", "sulfonamidoethanol", "alcohol"):
        family, families = "ontopfas:PfasPrecursor", {"ontopfas:PfasPrecursor"}
    else:
        family, families = None, set()                  # no matching class (e.g. phosphonic acids): leave the model's
    carbons = carbons_from_formula(formula) or sum(1 for a in atoms if a["el"] == "C")
    return {"carbons": carbons, "ether": "yes" if "ether" in g else "no", "family": family,
            "families": sorted(families), "group": group, "polyfluoro": poly}


def perfluoro_chain(smiles):
    """(n, kind): n = carbons in the largest connected run of perfluorinated carbons (no H, at least one F);
    kind = what that run is bonded to: 'telomer' (a CH2: n:2 fluorotelomers), 'sulfonyl' (an S: ECF sulfonyl
    chemistry, PFOS-like), 'acid' (a C=O), else 'other'. Used to predict what a precursor degrades into."""
    if not smiles:
        return 0, "other"
    atoms, bonds = parse_smiles(smiles)
    nb = {k: _neighbors(k, bonds) for k in range(len(atoms))}
    pf = {k for k, a in enumerate(atoms)
          if a["el"] == "C" and a["h"] == 0 and any(atoms[n]["el"] == "F" for n, _ in nb[k])}
    best, seen = set(), set()
    for start in pf:
        if start in seen:
            continue
        comp, stack = set(), [start]
        while stack:
            k = stack.pop()
            if k in comp:
                continue
            comp.add(k)
            stack += [n for n, _ in nb[k] if n in pf and n not in comp]
        seen |= comp
        if len(comp) > len(best):
            best = comp
    kind = "other"
    for k in best:
        for n, _ in nb[k]:
            if n in best or atoms[n]["el"] == "F":
                continue
            a = atoms[n]
            if a["el"] == "S":
                kind = "sulfonyl"
            elif a["el"] == "C" and a["h"] >= 2 and kind == "other":
                kind = "telomer"
            elif a["el"] == "C" and any(atoms[m]["el"] == "O" and o == 2 for m, o in nb[n]) and kind == "other":
                kind = "acid"
    return len(best), kind


def is_linear(smiles, chain_only=False):
    """True when no carbon is bonded to more than two carbons (an unbranched chain). With chain_only, only the
    perfluorinated carbons are looked at (the rest of a precursor, e.g. an N-ethyl group, may branch)."""
    if not smiles:
        return False
    atoms, bonds = parse_smiles(smiles)
    for k, a in enumerate(atoms):
        if a["el"] != "C":
            continue
        if chain_only and not (a["h"] == 0 and any(atoms[n]["el"] == "F" for n, _ in _neighbors(k, bonds))):
            continue
        if sum(1 for n, _ in _neighbors(k, bonds) if atoms[n]["el"] == "C") > 2:
            return False
    return True
