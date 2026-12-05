"""Declarative rule layer for yang4owl (noka-71p.3): YANG -> YANG schema graph -> SPARQL CONSTRUCT rules -> OWL.

yang4owl.py builds the OWL TBox and the SHACL shapes in Python. This module builds (part of) the same output
from declarative rules instead:

  1. pyang validates the modules exactly as yang4owl.py does (same staging, features, deviations), and the
     resolved schema tree (i_children) is emitted as a *YANG schema graph*: the YANG schema written as RDF
     facts (not RDFS), one node per schema node, with the facts a mapping needs (keyword, name, parent and
     nearest container / list, class path, provenance path, effective config, description, status, when,
     if-feature, ordered-by, the module of the augment that added it, the groupings whose nodes it
     receives), and one node per grouping. Vocabulary: ys:.
  2. The SPARQL CONSTRUCT rules in rules/*.rq run over that graph (rdflib) in two phases (see run_rules).

Coverage is by slice; COVERAGE selects the triples the rules cover from a yang4owl.py TBox, and
tests/test_rules.py checks that the rules produce exactly those for every committed conversion.

    python yang4owl_rules.py --yang-root yang --layer all --modules ietf-ni-location.yang \\
        --base-uri http://www.huawei.com/ontology --output rules-out.ttl [--yang-schema-graph yang-schema.ttl]
"""
import argparse
import logging
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from rdflib import BNode, Graph, Literal, Namespace
from rdflib.namespace import RDF, XSD
from rdflib.plugins.sparql.operators import register_custom_function

from yang4owl import YANGToOWL, extract_module_name, stage_yang_root

YS = Namespace("urn:yang4owl:schema#")
RULES = Path(__file__).resolve().parent / "rules"

YSF = Namespace("urn:yang4owl:function#")

# What the rules cover, as a query over a yang4owl.py TBox (?base: the ontology namespace): tests/test_rules.py
# checks that the rules produce exactly these triples. Each slice widens it.
COVERAGE = """
PREFIX rdf:  <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
PREFIX owl:  <http://www.w3.org/2002/07/owl#>
PREFIX prov: <http://www.w3.org/ns/prov#>
SELECT ?s ?p ?o WHERE {
  {   # slice 1: container / list classes; slice 2: their grouping and has_<list> shared-class links
    ?s prov:wasDerivedFrom ?pv FILTER(REGEX(STR(?pv), "[?](container|list)$"))
    ?s ?p ?o
    FILTER(?p IN (rdfs:label, rdfs:comment, prov:wasDerivedFrom, rdfs:isDefinedBy, prov:wasAttributedTo,
                  owl:deprecated, IRI(CONCAT(STR(?base), "isStateData")), IRI(CONCAT(STR(?base), "ifFeature")),
                  IRI(CONCAT(STR(?base), "orderedBy")))
           || (?p = rdf:type && ?o = owl:Class)
           || (?p = rdfs:subClassOf && (STRSTARTS(STR(?o), CONCAT(STR(?base), "grouping/"))
                                         || STRSTARTS(STR(?o), CONCAT(STR(?base), "shared-domain/has_"))
                                         || STRSTARTS(STR(?o), CONCAT(STR(?base), "shared-range/has_")))))
  } UNION {   # slice 2: grouping classes
    ?s a owl:Class FILTER(STRSTARTS(STR(?s), CONCAT(STR(?base), "grouping/")))
    ?s ?p ?o
  } UNION {   # slice 2: containment properties <parent>/has<Child>, list properties has_<list>, their shared classes
    { ?s rdfs:comment "Containment relation" }
    UNION { ?s a owl:ObjectProperty FILTER(STRSTARTS(STR(?s), CONCAT(STR(?base), "has_"))) }
    UNION { ?s a owl:Class FILTER(STRSTARTS(STR(?s), CONCAT(STR(?base), "shared-domain/has_"))
                                 || STRSTARTS(STR(?s), CONCAT(STR(?base), "shared-range/has_"))) }
    ?s ?p ?o
  }
}
"""


def _has_name(arg):
    """ysf:hasName(name): yang4owl.py's containment property name, 'has' + each '-'-separated word capitalised
    (Python str.capitalize: first letter upper, the rest lower)."""
    return Literal("has" + "".join(w.capitalize() for w in str(arg).split("-")))


register_custom_function(YSF.hasName, _has_name, override=True)

DATA = ("container", "list", "leaf", "leaf-list", "anydata", "anyxml", "choice", "case")
SKIP = ("rpc", "action", "notification", "input", "output")


def _norm(s: str) -> str:
    return " ".join(s.split())


class YangSchemaGraphBuilder:
    """pyang's validated tree (as yang4owl.py validates it) as an RDF YANG schema graph."""

    def __init__(self, yang_dir: str, main_module: str, features: Optional[Dict[str, Set[str]]] = None):
        self.conv = YANGToOWL(yang_dir, "urn:unused", features=features)
        self.conv.resolver.load_all_modules([main_module])
        self.conv._register_submodules()
        self.conv._validate_schema()
        self.graph = Graph()
        self.graph.bind("ys", YS)
        self._ids: Dict[int, BNode] = {}

    def build(self) -> Graph:
        for key, m in sorted(self.conv.resolver.modules.items()):
            for grp in m.search("grouping"):
                n = self._grouping(grp)
                self.graph.set((n, YS.topLevel, Literal(True)))
                self.graph.set((n, YS.module, Literal(extract_module_name(key))))
                d = grp.search_one("description")
                if d is not None and d.arg:
                    self.graph.set((n, YS.description, Literal(d.arg)))
        for key, m in sorted(self.conv.resolver.modules.items()):
            if m.keyword == "module":
                self._walk(m, None, None)
        return self.graph

    def _grouping(self, grp: Any) -> BNode:
        n = self._node(grp)
        if (n, RDF.type, YS.Grouping) not in self.graph:
            self.graph.add((n, RDF.type, YS.Grouping))
            self.graph.add((n, YS.name, Literal(grp.arg)))
            self.graph.add((n, YS.module, Literal(extract_module_name(grp.top.arg))))
        return n

    def _landing_uses(self, node: Any) -> List[Any]:
        """The uses whose nodes land on a container / list class: written in it or in a choice / case below
        it (choice and case are no classes), in an augment that adds nodes there, and the uses nested at the
        top of their groupings."""
        found: Dict[int, Any] = {}

        def add(holder: Any) -> None:
            for u in (s for s in holder.substmts if s.keyword == "uses"):
                if id(u) not in found:
                    found[id(u)] = u
                    g = getattr(u, "i_grouping", None)
                    if g is not None:
                        add(g)

        def scan(h: Any) -> None:
            add(h)
            for c in getattr(h, "i_children", None) or []:
                aug = getattr(c, "i_augment", None)
                if aug is not None:
                    add(aug)
                if c.keyword in ("choice", "case"):
                    scan(c)
        scan(node)
        return list(found.values())

    def _node(self, stmt: Any) -> BNode:
        if id(stmt) not in self._ids:
            self._ids[id(stmt)] = BNode()
        return self._ids[id(stmt)]

    def _prov_path(self, stmt: Any) -> str:
        """yang4owl.py's provenance path: prefix:name?keyword of each data node from the top (choice and case
        left out), each qualified by the namespace the node belongs to (its i_module)."""
        segs: List[str] = []
        n = stmt
        while n is not None and n.keyword not in ("module", "submodule"):
            if n.keyword not in ("choice", "case"):
                segs.append(self.conv._get_prov_segment(n))
            n = self.conv._schema_up(n)
        return "/".join(reversed(segs))

    def _augment_module(self, stmt: Any) -> Optional[str]:
        """The module of the innermost top-level augment that added the node (or an ancestor), if any."""
        n = stmt
        while n is not None and n.keyword not in ("module", "submodule"):
            aug = getattr(n, "i_augment", None)
            if aug is not None and aug.parent.keyword in ("module", "submodule"):
                return extract_module_name(aug.top.arg)
            n = self.conv._schema_up(n)
        return None

    def _walk(self, parent: Any, parent_node: Optional[BNode], data_parent: Optional[BNode]) -> None:
        for c in getattr(parent, "i_children", None) or []:
            if c.keyword in SKIP or c.keyword not in DATA:
                continue
            n = self._node(c)
            g = self.graph
            g.add((n, RDF.type, YS.SchemaNode))
            g.add((n, YS.keyword, Literal(c.keyword)))
            g.add((n, YS.name, Literal(c.arg)))
            if parent_node is not None:
                g.add((n, YS.parent, parent_node))
            if data_parent is not None:
                g.add((n, YS.dataParent, data_parent))     # nearest container / list (choice, case skipped)
            if c.keyword not in ("choice", "case"):
                g.add((n, YS.classPath, Literal(self.conv._class_path(c))))
                g.add((n, YS.provPath, Literal(self._prov_path(c))))
            cfg = getattr(c, "i_config", None)
            if cfg is not None:
                g.add((n, YS.config, Literal(bool(cfg), datatype=XSD.boolean)))
            for kw, pred in (("description", YS.description), ("status", YS.status), ("ordered-by", YS.orderedBy)):
                s = c.search_one(kw)
                if s is not None and s.arg:
                    g.add((n, pred, Literal(s.arg)))
            for kw, pred in (("when", YS.when), ("if-feature", YS.ifFeature)):
                for s in c.search(kw):
                    g.add((n, pred, Literal(_norm(s.arg))))
            mod = self._augment_module(c)
            if mod is not None:
                g.add((n, YS.augmentModule, Literal(mod)))
            if c.keyword in ("container", "list"):
                for u in self._landing_uses(c):
                    if getattr(u, "i_grouping", None) is not None:
                        g.add((n, YS.usesGrouping, self._grouping(u.i_grouping)))
            self._walk(c, n, n if c.keyword in ("container", "list") else data_parent)


def run_rules(schema: Graph, base_uri: str) -> Graph:
    """Run the rules over the YANG schema graph (?base bound to the ontology namespace). Phase 1
    (rules/1*-8*.rq) maps schema nodes; phase 2 (rules/9*.rq) runs over the schema graph plus phase 1's
    output and finishes what needs all of it (e.g. shared domains). The ys: facts phase 1 hands to phase 2
    (ys:rawDomain, ...) are dropped from the result."""
    base = Literal(base_uri.rstrip("/") + "/")
    rules = sorted(RULES.glob("*.rq"))
    phase1 = Graph()
    for rq in (r for r in rules if not r.name.startswith("9")):
        for t in schema.query(rq.read_text(encoding="utf-8"), initBindings={"base": base}):
            phase1.add(t)
    both = schema + phase1
    out = Graph()
    for t in phase1:
        out.add(t)
    for rq in (r for r in rules if r.name.startswith("9")):
        for t in both.query(rq.read_text(encoding="utf-8"), initBindings={"base": base}):
            out.add(t)
    for t in [t for t in out if str(t[1]).startswith(str(YS))]:
        out.remove(t)
    return out


def build(yang_dir: str, main_module: str, base_uri: str, features: Optional[Dict[str, Set[str]]] = None):
    """(rule output, YANG schema graph) for a staged YANG directory."""
    schema = YangSchemaGraphBuilder(yang_dir, main_module, features).build()
    return run_rules(schema, base_uri), schema


def build_from_root(yang_root: str, layer: Optional[int], only: Optional[List[str]], main_module: str,
                    base_uri: str, features: Optional[Dict[str, Set[str]]] = None):
    """Stage a layered root as yang4owl.py does, then build."""
    with tempfile.TemporaryDirectory(prefix="yang4owl-rules-") as tmp:
        stage_yang_root(Path(yang_root), layer, only, Path(tmp))
        return build(tmp, only[0] if only else main_module, base_uri, features)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--yang-root", required=True)
    ap.add_argument("--layer", default="all")
    ap.add_argument("--only", nargs="+", action="extend", default=None)
    ap.add_argument("--modules", default="ietf-ni-location.yang")
    ap.add_argument("--features", action="append", default=None, metavar="MODULE:FEATURE[,FEATURE...]")
    ap.add_argument("--base-uri", default="http://example.org/ontology")
    ap.add_argument("--output", required=True)
    ap.add_argument("--yang-schema-graph", help="also write the YANG schema graph here")
    args = ap.parse_args()
    logging.getLogger("yang4owl").setLevel(logging.WARNING)
    features = None
    if args.features:
        features = {}
        for spec in args.features:
            mod, _, names = spec.partition(":")
            features.setdefault(mod, set()).update(n for n in names.split(",") if n)
    layer = None if str(args.layer).lower() == "all" else int(args.layer)
    out, schema = build_from_root(args.yang_root, layer, args.only, args.modules, args.base_uri, features)
    out.serialize(args.output, format="turtle")
    if args.yang_schema_graph:
        schema.serialize(args.yang_schema_graph, format="turtle")
    print(f"{len(out)} triples from {len(list(RULES.glob('*.rq')))} rules ({len(schema)} YANG schema graph triples)")


if __name__ == "__main__":
    main()
