"""The declarative rule layer (yang4owl_rules.py, rules/*.rq) reproduces the slice of yang4owl.py's TBox it
covers: for every committed conversion and the RFC 7950 fixtures, the rule output equals the triples of
the covered predicates on the covered subjects in the Python-built TBox."""
import re
import sys

import pytest
import rdflib
from rdflib.namespace import OWL, RDF

from conftest import OUTPUTS, run_converter
from helpers import BASE_URI, EX, PROV, REPO

sys.path.insert(0, str(REPO))
from yang4owl_rules import COVERED, build_from_root  # noqa: E402

NS = {"rdf": RDF, "rdfs": rdflib.RDFS, "owl": OWL, "prov": PROV, "ex": EX}


def _term(qname):
    pfx, local = qname.split(":", 1)
    return NS[pfx][local]


def python_slice(tbox: rdflib.Graph) -> rdflib.Graph:
    """The covered triples of a Python-built TBox: subjects derived from a covered keyword (by their
    provenance), covered predicates (rdf:type only with the object named)."""
    out = rdflib.Graph()
    for keywords, preds in COVERED.values():
        subjects = {s for s, o in tbox.subject_objects(PROV.wasDerivedFrom)
                    if re.search(r"\?(%s)$" % "|".join(keywords), str(o))}
        for spec in preds:
            parts = spec.split()
            p = _term(parts[0])
            want = _term(parts[1]) if len(parts) > 1 else None
            for s in subjects:
                for o in tbox.objects(s, p):
                    if want is None or o == want:
                        out.add((s, p, o))
    return out


def _args(args):
    """(layer, only, modules, features) from yang4owl.py arguments as tests/conftest.py writes them."""
    layer, only, modules, features = None, None, "ietf-ni-location.yang", None
    it = iter(args)
    for a in it:
        if a == "--layer":
            v = next(it)
            layer = None if v == "all" else int(v)
        elif a == "--only":
            only = [next(it)]
        elif a == "--modules":
            modules = next(it)
        elif a == "--features":
            mod, _, names = next(it).partition(":")
            features = (features or {})
            features.setdefault(mod, set()).update(n for n in names.split(",") if n)
        elif only is not None and not a.startswith("--"):
            only.append(a)
    return layer, only, modules, features


def assert_same(python: rdflib.Graph, rules: rdflib.Graph):
    want, got = python_slice(python), set(rules)
    missing = sorted(set(want) - got)
    extra = sorted(got - set(want))
    assert not missing and not extra, {"missing from rules": missing[:8], "extra in rules": extra[:8],
                                       "counts": (len(want), len(got))}


@pytest.mark.parametrize("name", sorted(OUTPUTS))
def test_rules_match_committed_conversions(generated, name):
    layer, only, modules, features = _args(OUTPUTS[name][0])
    rules, _ = build_from_root(str(REPO / "yang"), layer, only, modules, BASE_URI, features)
    assert len(rules) > 0
    assert_same(rdflib.Graph().parse(generated[name][0]), rules)


FIXTURE_RUNS = [
    ["--only", "structure-test.yang"],
    ["--only", "misc-test.yang"],
    ["--only", "dev-dev.yang"],
    ["--only", "feature-test.yang", "--features", "feature-test:fast"],
]


@pytest.mark.parametrize("args", FIXTURE_RUNS, ids=lambda a: " ".join(a[1:]))
def test_rules_match_fixture_conversions(fixture_root, tmp_path, args):
    ttl, _, _ = run_converter(args, tmp_path, "fx", yang_root=fixture_root)
    layer, only, modules, features = _args(args)
    rules, _ = build_from_root(str(fixture_root), layer, only, modules, BASE_URI, features)
    assert_same(rdflib.Graph().parse(ttl), rules)
