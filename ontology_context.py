"""--ontology_context: give the witness the ontology's own definitions of the terms an intent uses.

For each intent, the terms are the classes and properties in its triple templates (ontopfas:numberOfCarbons,
ontopfas:Pfas, ...) and the classes a slot can take as its value (the options of pfas_family: ontopfas:Pfca, ...).
For each term the ontology gives its label, its definition (skos:definition, rdfs:comment or obo:IAO_0000115) and,
for classes, its named superclasses. The lines are built once per intent and added to the witness prompt, e.g.

    ontopfas:numberOfCarbons (number of carbons): Number of atoms of carbons in the molecule.
    ontopfas:Pfoa (Pfoa), a kind of LongChainPfas, Pfca: PFOA is a specific PFCA with the formula C7F15COOH ...

Terms the ontology does not define, and the few in SKIP whose definition is wrong, are left out. Works for any contract with a `prefixes` section.
"""
import re

from rdflib import Graph, Namespace, RDFS, URIRef

SKOS = Namespace("http://www.w3.org/2004/02/skos/core#")
OBO_DEF = URIRef("http://purl.obolibrary.org/obo/IAO_0000115")
CURIE = re.compile(r"^([A-Za-z][\w-]*):([\w.-]+)$")
MAX_CHARS = 300
# definitions in the OntoPFAS file that would mislead the witness (left out, and worth reporting to its authors)
SKIP = {
    "schema:name": "defined as 'Name of the organization.', but used for substances, cities, datasets...",
    "ontopfas:isEther": "defined as 'Capability of a PFAS to move into the air.', a copy of a volatility definition",
}

_graph = None
_lines = {}


def _load(path):
    global _graph
    if _graph is None:
        _graph = Graph()
        _graph.parse(path)
    return _graph


def _local(uri):
    return re.split(r"[#/]", str(uri))[-1]


def _first(g, s, preds):
    for p in preds:
        for o in g.objects(s, p):
            if str(o).strip():
                return " ".join(str(o).split())
    return None


def terms_of(intent_def, types, prefixes):
    """CURIEs (prefix:name) used by an intent's triples and by the class options of its slots."""
    slots = {**intent_def["preconditions"]["slots"], **intent_def["postconditions"]["slots"]}
    out = []
    for triple in intent_def["postconditions"]["triples"]:
        for part in triple:
            part = str(part)
            if part in slots:                              # a slot whose values are classes (pfas_family)
                out += [str(o) for o in types.get(slots[part], {}).get("options", []) or []]
            else:
                out.append(part)
    return list(dict.fromkeys(t for t in out if (m := CURIE.match(t)) and m.group(1) in prefixes))


def lines_for(intent, intent_def, types, prefixes, ontology_path):
    if intent in _lines:
        return _lines[intent]
    g = _load(ontology_path)
    lines = []
    for curie in terms_of(intent_def, types, prefixes):
        if curie in SKIP:
            continue
        prefix, name = curie.split(":", 1)
        s = URIRef(prefixes[prefix] + name)
        definition = _first(g, s, (SKOS.definition, OBO_DEF, RDFS.comment))
        if not definition:
            continue
        label = _first(g, s, (RDFS.label,))
        parents = sorted({_local(o) for o in g.objects(s, RDFS.subClassOf) if isinstance(o, URIRef)})
        head = curie + (f" ({label})" if label and label.lower() != name.lower() else "")
        if parents:
            head += ", a kind of " + ", ".join(parents)
        if len(definition) > MAX_CHARS:
            definition = definition[:MAX_CHARS].rsplit(" ", 1)[0] + " ..."
        lines.append(f"{head}: {definition}")
    _lines[intent] = lines
    return lines
