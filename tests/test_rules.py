"""The declarative rule layer (yang4owl_rules.py, rules/*.rq) reproduces the part of yang4owl.py's TBox it
covers: for every committed conversion and the RFC 7950 fixtures, the rule output equals the triples
yang4owl_rules.COVERAGE selects from the Python-built TBox."""
import collections
import sys

import pytest
import rdflib
from rdflib import BNode, URIRef

from conftest import ARCHIVED_TOP, OUTPUTS, run_converter
from helpers import BASE_URI, EX, REPO

sys.path.insert(0, str(REPO))
from yang4owl_rules import COVERAGE, build_from_root  # noqa: E402


def python_slice(tbox: rdflib.Graph) -> rdflib.Graph:
    """The triples of a Python-built TBox the rules cover (yang4owl_rules.COVERAGE)."""
    out = rdflib.Graph()
    for row in tbox.query(COVERAGE, initBindings={"base": rdflib.Literal(str(EX))}):
        out.add((row.s, row.p, row.o))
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


def shape_statements(g: rdflib.Graph):
    """Per named subject of a SHACL graph, its statements with blank-node objects expanded recursively (the
    shapes' blank nodes have no names to compare by)."""
    def canon(n, depth=0):
        if isinstance(n, BNode) and depth < 256:
            return "[" + "; ".join(sorted(f"{p} {canon(o, depth + 1)}" for p, o in g.predicate_objects(n))) + "]"
        return n.n3()
    out = collections.defaultdict(collections.Counter)
    for s, p, o in g:
        if isinstance(s, URIRef):
            out[s][f"{p} {canon(o)}"] += 1
    return out


def shacl_diff(python: rdflib.Graph, rules: rdflib.Graph):
    """(statements only in python, statements only in rules), per named subject. The rule output is compared
    as the CLI writes it (Turtle: an xsd:decimal 0 is written 0.0)."""
    rules = rdflib.Graph().parse(data=rules.serialize(format="turtle"), format="turtle")
    a, b = shape_statements(python), shape_statements(rules)
    missing, extra = {}, {}
    for s in set(a) | set(b):
        m, e = a.get(s, collections.Counter()) - b.get(s, collections.Counter()), \
            b.get(s, collections.Counter()) - a.get(s, collections.Counter())
        if m:
            missing[s] = m
        if e:
            extra[s] = e
    return missing, extra


def assert_same(python: rdflib.Graph, rules: rdflib.Graph):
    want, got = python_slice(python), set(rules)
    missing = sorted(set(want) - got)
    extra = sorted(got - set(want))
    assert not missing and not extra, {"missing from rules": missing[:8], "extra in rules": extra[:8],
                                       "counts": (len(want), len(got))}


@pytest.mark.parametrize("name", sorted(OUTPUTS))
def test_rules_match_committed_conversions(generated, name):
    layer, only, modules, features = _args(OUTPUTS[name][0])
    rules, shacl, _ = build_from_root(str(REPO / "yang"), layer, only, modules, BASE_URI, features)
    assert len(rules) > 0
    assert_same(rdflib.Graph().parse(generated[name][0]), rules)
    # SHACL (slice 5, in progress): every shape statement the rules make is one yang4owl.py makes
    _, extra = shacl_diff(rdflib.Graph().parse(generated[name][1]), shacl)
    assert not extra, {str(s): list(e)[:3] for s, e in list(extra.items())[:5]}


@pytest.mark.xfail(reason="noka-71p.3 slice 5: the SHACL rules are not complete yet", strict=True)
def test_rules_shacl_matches_combined(generated):
    layer, only, modules, features = _args(OUTPUTS["combined"][0])
    _, shacl, _ = build_from_root(str(REPO / "yang"), layer, only, modules, BASE_URI, features)
    missing, extra = shacl_diff(rdflib.Graph().parse(generated["combined"][1]), shacl)
    assert not missing and not extra


FIXTURE_RUNS = [
    ["--only", "structure-test.yang"],
    ["--only", "misc-test.yang"],
    ["--only", "facets-test.yang"],
    ["--only", "xpath-test.yang"],
    ["--only", "unit-test.yang"],
    ["--only", "mw-test.yang"],
    ["--only", "rev-mismatch.yang"],
    ["--only", "dev-dev.yang"],
    ["--only", "dev-target.yang"],
    ["--only", "feature-test.yang"],
    ["--only", "feature-test.yang", "--features", "feature-test:fast"],
    ["--only", "feature-test.yang", "--features", "feature-test:turbo"],
    ["--only", "feature-test.yang", "--features", "feature-test:fast,turbo"],
    ["--only", "feature-test.yang", "--features", "feature-test:"],
]


@pytest.mark.parametrize("args", FIXTURE_RUNS, ids=lambda a: " ".join(a[1:]))
def test_rules_match_fixture_conversions(fixture_root, tmp_path, args):
    ttl, shacl_file, _ = run_converter(args, tmp_path, "fx", yang_root=fixture_root)
    layer, only, modules, features = _args(args)
    rules, shacl, _ = build_from_root(str(fixture_root), layer, only, modules, BASE_URI, features)
    assert_same(rdflib.Graph().parse(ttl), rules)
    _, extra = shacl_diff(rdflib.Graph().parse(shacl_file), shacl)
    assert not extra, {str(s): list(e)[:3] for s, e in list(extra.items())[:5]}


def test_rules_match_archived_vpn_models(archived, archived_root):
    rules, _, _ = build_from_root(str(archived_root), None, list(ARCHIVED_TOP), ARCHIVED_TOP[0], BASE_URI)
    assert_same(archived[0], rules)
