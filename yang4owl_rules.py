"""Declarative rule layer for yang4owl (noka-71p.3): YANG -> YANG schema graph -> SPARQL CONSTRUCT rules -> OWL.

yang4owl.py builds the OWL TBox and the SHACL shapes in Python. This module builds the same output from
declarative rules instead:

  1. pyang validates the modules exactly as yang4owl.py does (same staging, features, deviations), and the
     resolved schema tree (i_children) is emitted as a *YANG schema graph*: the YANG schema written as RDF
     facts (not RDFS), one node per schema node, with the facts a mapping needs (keyword, name, parent and
     nearest container / list, class path, provenance path, effective config, description, status, when,
     if-feature, ordered-by, the module of the augment that added it, the groupings whose nodes it
     receives; for leaves the type chain as pyang resolved it, units and the leafref target's class), one
     node per grouping, and the module-level definitions (modules, extensions, features, identities,
     top-level typedefs with their enums, rpcs / notifications / actions). Vocabulary: ys:.
     For the SHACL it also carries where each node lands on its class (uses / augment 'when', top-level
     augment, cases), list keys and unique, defaults, require-instance and each type use's restrictions.
  2. The SPARQL rules in rules/ run over that graph (rdflib) in phases (see run_rules): CONSTRUCT rules
     (*.rq) and the pragmatics overlay as a SPARQL Update (rules/80-pragmatics.ru, left out with --raw).
  3. must / when: yang4owl.py's XPath translator runs against the rule-built TBox and hands each
     expression on as facts (YangSchemaGraphBuilder.xpath_facts).
  4. The SHACL rules in rules/shacl/ run the same way over the schema graph, the TBox and those facts.

tests/test_rules.py checks that the TBox equals yang4owl.py's (COVERAGE: the whole TBox) and the SHACL is
isomorphic to it, for every committed conversion, the RFC 7950 fixtures and the archived VPN models.

    python yang4owl_rules.py --yang-root yang --layer all --modules ietf-ni-location.yang \\
        --base-uri http://www.huawei.com/ontology --output rules-out.ttl [--yang-schema-graph yang-schema.ttl]
"""
import argparse
import logging
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from rdflib import BNode, Graph, Literal, Namespace, URIRef
from rdflib.namespace import OWL, RDF, RDFS, XSD
from rdflib.plugins.sparql.operators import register_custom_function

from yang4owl import (ClassTreeXPathEnv, IdentityResolver, SiblingXPathEnv, XNode, XPathToSparql, YANGToOWL,
                      YangFacets, extract_module_name, stage_yang_root)

YS = Namespace("urn:yang4owl:schema#")
RULES = Path(__file__).resolve().parent / "rules"

YSF = Namespace("urn:yang4owl:function#")

# What the rules cover, as a query over a yang4owl.py TBox (?base: the ontology namespace): tests/test_rules.py
# checks that the rules produce exactly these triples. Since slice 4: the whole TBox.
COVERAGE = """
SELECT ?s ?p ?o WHERE { ?s ?p ?o }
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
        self.conv._register_all_typedefs()
        self.graph = Graph()
        self.graph.bind("ys", YS)
        self._ids: Dict[int, BNode] = {}
        self._stmts: Dict[BNode, Any] = {}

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
            self._module_facts(key, m)
        for key, m in sorted(self.conv.resolver.modules.items()):
            if m.keyword == "module":
                self._walk(m, None, None)
        return self.graph

    def _module_facts(self, key: str, m: Any) -> None:
        """The module-level definitions of a module or submodule (a submodule's count as its module's, 7.2):
        the module itself (version, revision, namespace, prefix, imports, extensions), its features
        (ys:supported: the converter's --features closure), identities with their bases, top-level typedefs
        (with their types, so enumerations carry their enums) and rpcs / notifications."""
        g = self.graph
        mod = extract_module_name(key)
        mn = self._node(m)
        g.add((mn, RDF.type, YS.Module))
        g.add((mn, YS.name, Literal(mod)))
        g.add((mn, YS.keyword, Literal(m.keyword)))
        g.add((mn, YS.arg, Literal(m.arg)))
        if m.keyword == "module":
            yv = m.search_one("yang-version")
            g.add((mn, YS.yangVersion, Literal(yv.arg if yv is not None else "1")))
            rev = self.conv._latest_revision(m)
            if rev:
                g.add((mn, YS.revision, Literal(rev)))
            for kw, pred in (("namespace", YS.namespace), ("prefix", YS.prefix), ("description", YS.description)):
                x = m.search_one(kw)
                if x is not None and x.arg:
                    g.add((mn, pred, Literal(x.arg)))
        for imp in m.search("import"):
            g.add((mn, YS.imports, Literal(extract_module_name(imp.arg))))
        for ext in m.search("extension"):
            en = self._node(ext)
            g.add((en, RDF.type, YS.Extension))
            g.add((en, YS.module, Literal(mod)))
            g.add((en, YS.name, Literal(ext.arg)))
            a = ext.search_one("argument")
            if a is not None:
                g.add((en, YS.argument, Literal(a.arg)))
            d = ext.search_one("description")
            if d is not None and d.arg:
                g.add((en, YS.description, Literal(d.arg)))
        self._extension_uses(m, mn)
        for f in m.search("feature"):
            fn = self._node(f)
            g.add((fn, RDF.type, YS.Feature))
            g.add((fn, YS.module, Literal(mod)))
            g.add((fn, YS.name, Literal(f.arg)))
            g.add((fn, YS.supported, Literal(self.conv._feature_supported(mod, f.arg))))
            d = f.search_one("description")
            if d is not None and d.arg:
                g.add((fn, YS.description, Literal(d.arg)))
        for i in m.search("identity"):
            n = self._node(i)
            g.add((n, RDF.type, YS.Identity))
            g.add((n, YS.module, Literal(mod)))
            g.add((n, YS.name, Literal(i.arg)))
            g.add((n, YS.provPath, Literal(self.conv._get_prov_segment(i))))
            d = i.search_one("description")
            if d is not None and d.arg:
                g.add((n, YS.description, Literal(d.arg)))
            for x in i.search("if-feature"):
                g.add((n, YS.ifFeature, Literal(x.arg)))
            self._extension_uses(i, n)
            for b in i.search("base"):
                bn = BNode()
                g.add((n, YS.base, bn))
                ident = getattr(b, "i_identity", None)
                bmod = ident.i_module.i_modulename if ident is not None else self.conv._get_typedef_module(b)
                g.add((bn, YS.module, Literal(extract_module_name(bmod))))
                g.add((bn, YS.name, Literal(b.arg.split(":")[-1])))
        for td in m.search("typedef"):
            tn = self._node(td)
            g.add((tn, RDF.type, YS.Typedef))
            g.add((tn, YS.topLevel, Literal(True)))
            g.add((tn, YS.module, Literal(mod)))
            g.add((tn, YS.definedIn, Literal(mod)))   # the module or submodule whose file holds it
            g.add((tn, YS.name, Literal(td.arg)))
            tu = td.search_one("units")
            if tu is not None:
                g.add((tn, YS.units, Literal(tu.arg)))
            t = td.search_one("type")
            if t is not None:
                g.add((tn, YS.type, self._type_use(t)))
        for op in m.search("rpc") + m.search("notification"):
            self._operation(op, mod, None)

    def _operation(self, op: Any, mod: str, on: Optional[BNode]) -> None:
        """An rpc, a notification or an action: name, module, provenance segment, description, status, the
        names of its top-level payload nodes (as yang4owl.py lists them) and, for an action or a nested
        notification, the container / list it is defined on (ys:operationOf)."""
        g = self.graph
        n = self._node(op)
        g.add((n, RDF.type, YS.Operation))
        g.add((n, YS.keyword, Literal(op.keyword)))
        g.add((n, YS.name, Literal(op.arg)))
        g.add((n, YS.module, Literal(mod)))
        g.add((n, YS.provPath, Literal(self.conv._get_prov_segment(op))))
        for kw, pred in (("description", YS.description), ("status", YS.status)):
            x = op.search_one(kw)
            if x is not None and x.arg:
                g.add((n, pred, Literal(x.arg)))
        if on is not None:
            g.add((n, YS.operationOf, on))

        def payload(node: Any) -> List[str]:
            names: List[str] = []
            for sub in getattr(node, "substmts", []) or []:
                kw = getattr(sub, "keyword", None)
                if kw in ("leaf", "leaf-list", "container", "list", "anydata", "anyxml"):
                    names.append(sub.arg.split(":")[-1])
                elif kw in ("choice", "case", "input", "output"):
                    names.extend(payload(sub))
                elif kw == "uses":
                    grp = getattr(sub, "i_grouping", None)
                    names.extend(payload(grp) if grp is not None else [sub.arg.split(":")[-1]])
            return names
        for name in dict.fromkeys(payload(op)):
            g.add((n, YS.payload, Literal(name)))

    def _extension_uses(self, stmt: Any, n: BNode) -> None:
        """Extension statements on a node (7.19) as 'module:extension argument' (ys:extension)."""
        for x in getattr(stmt, "substmts", []) or []:
            if isinstance(getattr(x, "keyword", None), tuple):
                pfx, name = x.keyword
                ext = getattr(x, "i_extension", None)
                mod = (extract_module_name(ext.i_module.i_modulename) if ext is not None
                       else self.conv._get_target_module_from_prefix(x, pfx))
                self.graph.add((n, YS.extension, Literal(f"{mod}:{name}" + (f" {x.arg}" if x.arg else ""))))

    def _grouping(self, grp: Any) -> BNode:
        n = self._node(grp)
        if (n, RDF.type, YS.Grouping) not in self.graph:
            self.graph.add((n, RDF.type, YS.Grouping))
            self.graph.add((n, YS.name, Literal(grp.arg)))
            self.graph.add((n, YS.module, Literal(extract_module_name(grp.top.arg))))
        return n

    def _leaf_facts(self, leaf: Any, n: BNode) -> None:
        """A leaf's type (ys:type, see _type_use), units, and for a leafref the class path of the container /
        list holding the node pyang resolved its path to (ys:leafrefClassPath)."""
        g = self.graph
        t = leaf.search_one("type")
        if t is not None:
            g.add((n, YS.type, self._type_use(t)))
        u = leaf.search_one("units")
        if u is not None:
            g.add((n, YS.units, Literal(u.arg)))
        if t is not None and not self.conv._require_instance(t):
            g.add((n, YS.requireInstance, Literal(False)))
        # default (7.6.1, 7.7.4): the node's own, else the nearest typedef's; for an identityref, the identity
        dflts, src = leaf.search("default"), leaf
        if not dflts and t is not None:
            for x in self.conv._type_chain(t):
                td = self.conv._lookup_typedef(x)
                if td is not None and td[2].search_one("default") is not None:
                    dflts, src = [td[2].search_one("default")], td[2]
                    break
        info = self.conv._leaf_type_info(leaf) if dflts else None
        ident = info is not None and getattr(info[1], "arg", None) == "identityref"
        for d in dflts:
            dn = BNode()
            g.add((n, YS.default, dn))
            g.add((dn, YS.value, Literal(d.arg)))
            if ident:
                g.add((dn, YS.identityPath, Literal(str(self.conv._get_identity_uri(src, d.arg))[len(str(self.conv.ex)):])))
        ptr = getattr(leaf, "i_leafref_ptr", None)
        if ptr and ptr[0] is not None:
            up = self.conv._schema_up(ptr[0])
            while up is not None and up.keyword in ("choice", "case"):
                up = self.conv._schema_up(up)
            if up is not None and up.keyword in ("container", "list"):
                g.add((n, YS.leafrefClassPath, Literal(self.conv._class_path(up))))

    def _type_use(self, t: Any) -> BNode:
        """A type statement as a ys:TypeUse: its argument as written (ys:arg), the module it is written in,
        the top-level typedef pyang resolved it to (ys:typedef: module, name, units, and that typedef's own
        ys:type, so ys:typedef/ys:type steps down the chain to a built-in type), its union members
        (ys:member), its first identityref base (ys:baseModule / ys:baseName) and its leafref path."""
        n = self._node(t)
        g = self.graph
        if (n, RDF.type, YS.TypeUse) in g:
            return n
        g.add((n, RDF.type, YS.TypeUse))
        g.add((n, YS.arg, Literal(t.arg)))
        g.add((n, YS.fullFacets, self._facets(t, False)))
        g.add((n, YS.ownFacets, self._facets(t, True)))
        g.add((n, YS.module, Literal(self.conv._get_typedef_module(t))))
        td = getattr(t, "i_typedef", None)
        if td is None and t.arg not in self.conv.YANG_BUILTINS:
            # pyang leaves the type unresolved when the import names a revision that is not loaded (7.1.5);
            # yang4owl.py warns and uses the loaded revision's typedef
            hit = self.conv._lookup_typedef(t)
            td = hit[2] if hit is not None else None
        if td is not None and td.parent.keyword in ("module", "submodule"):
            tn = self._node(td)
            g.add((n, YS.typedef, tn))
            if (tn, RDF.type, YS.Typedef) not in g:
                g.add((tn, RDF.type, YS.Typedef))
                g.add((tn, YS.module, Literal(self.conv._get_typedef_module(td))))
                g.add((tn, YS.name, Literal(td.arg)))
                tu = td.search_one("units")
                if tu is not None:
                    g.add((tn, YS.units, Literal(tu.arg)))
                tt = td.search_one("type")
                if tt is not None:
                    g.add((tn, YS.type, self._type_use(tt)))
        for i, m in enumerate(t.search("type")):
            mn = self._type_use(m)
            g.add((n, YS.member, mn))
            g.add((mn, YS.memberIndex, Literal(i)))
        b = t.search_one("base")
        if b is not None:
            ident = getattr(b, "i_identity", None)
            mod = ident.i_module.i_modulename if ident is not None else self.conv._get_typedef_module(t)
            g.add((n, YS.baseModule, Literal(extract_module_name(mod))))
            g.add((n, YS.baseName, Literal(b.arg.split(":")[-1])))
        p = t.search_one("path")
        if p is not None:
            g.add((n, YS.path, Literal(p.arg)))
        if t.arg == "enumeration":
            spec = getattr(t, "i_type_spec", None)
            values = dict(spec.enums) if spec is not None and hasattr(spec, "enums") else self.conv._enum_values(t)
            for i, e in enumerate(t.search("enum")):
                en = self._node(e)
                g.add((n, YS.enum, en))
                g.add((en, YS.name, Literal(e.arg)))
                g.add((en, YS["index"], Literal(i)))
                g.add((en, YS.value, Literal(values[e.arg])))
                d = e.search_one("description")
                if d is not None and d.arg:
                    g.add((en, YS.description, Literal(d.arg)))
        return n

    def _facets(self, t: Any, own_only: bool) -> BNode:
        """The restrictions a value of type t must meet (yang4owl.py _add_facets, as YANG facts): range and
        length intervals intersected along the typedef chain (ys:interval: facet, index, lo, hi; a length bound
        equal to the natural one is left out), patterns (ys:pattern, ys:invertPattern: as written, plus the
        ones decimal64 fraction-digits, binary length and bits imply), error-message / error-app-tag
        annotations and bit positions. own_only: the statement's own restrictions (a typedef's are reached
        through sh:node)."""
        g = self.graph
        conv = self.conv
        fn = BNode()
        chain = conv._type_chain(t)
        builtin = getattr(chain[-1], "arg", None) if chain else None
        if builtin not in conv.YANG_BUILTINS:
            builtin = None
        levels = chain[:1] if own_only else chain
        full = not own_only or len(chain) == 1
        fd = None
        for x in chain:
            f = x.search_one("fraction-digits")
            if f is not None:
                fd = int(f.arg)
        bounds = YangFacets.value_bounds(builtin, fd) if builtin else None

        def effective(keyword: str, natural: Any, decimal: bool) -> Any:
            ivs = None
            for x in levels:
                r = x.search_one(keyword)
                if r is None:
                    continue
                try:
                    level = YangFacets.parse_intervals(r.arg, natural, decimal)
                except (ValueError, ArithmeticError):
                    continue
                ivs = level if ivs is None else YangFacets.intersect(ivs, level)
            return ivs

        def intervals(kind: str, ivs: Any, natural: Any) -> None:
            for i, (lo, hi) in enumerate(ivs):
                iv = BNode()
                g.add((fn, YS.interval, iv))
                g.add((iv, YS.facet, Literal(kind)))
                g.add((iv, YS["index"], Literal(i)))
                if natural is None or lo != natural[0]:
                    g.add((iv, YS.lo, Literal(lo)))
                if natural is None or hi != natural[1]:
                    g.add((iv, YS.hi, Literal(hi)))
        rng = effective("range", bounds, builtin == "decimal64")
        if builtin == "decimal64" and bounds and full:
            intervals("range", YangFacets.intersect(rng or [bounds], [bounds]), None)
        elif rng:
            intervals("range", rng, None)
        lng = effective("length", YangFacets.LENGTH_BOUNDS, False)
        if lng:
            if builtin == "binary":
                g.add((fn, YS.pattern, Literal(YangFacets.binary_length_pattern(lng))))
            else:
                intervals("length", lng, YangFacets.LENGTH_BOUNDS)
        for x in levels:
            for pat in x.search("pattern"):
                mod = pat.search_one("modifier")
                g.add((fn, YS.invertPattern if mod is not None and mod.arg == "invert-match" else YS.pattern,
                       Literal(pat.arg)))
        if builtin == "decimal64" and fd and full:
            g.add((fn, YS.pattern, Literal(YangFacets.fraction_digits_pattern(fd))))
        for x in levels:
            for r in [y for kw in ("range", "length", "pattern") for y in x.search(kw)]:
                for kw, pred in (("error-message", YS.errorMessage), ("error-app-tag", YS.errorAppTag)):
                    e = r.search_one(kw)
                    if e is not None:
                        g.add((fn, pred, Literal(f"{r.keyword} {r.arg}: {e.arg}")))
        if builtin == "bits":
            positions = conv._bit_positions(chain)
            for x in levels:
                names = [b.arg for b in x.search("bit")]
                if names:
                    for nm in names:
                        g.add((fn, YS.bitPosition, Literal(f"{nm} {positions.get(nm)}")))
                    g.add((fn, YS.pattern, Literal(YangFacets.bits_pattern(names))))
                    g.add((fn, YS.invertPattern, Literal(YangFacets.bits_duplicate_pattern())))
                    break
        return fn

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
            self._stmts[self._ids[id(stmt)]] = stmt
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

    # ------------------------------------------------------------------ must / when (XPath)

    def xpath_facts(self, work: Graph, base: str) -> Graph:
        """must / when as SPARQL, between the TBox and the SHACL rules. The XPath translation stays in Python
        (yang4owl.py XPathToSparql); it reads the class tree and leaf properties from the rule-built TBox as
        yang4owl.py has them then (domains and ranges before unification), and hands on per expression a
        ys:XPathConstraint: the shape it goes on (ys:owner), its condition and guard, message,
        expression, error-app-tag; or, untranslated, the expression to record (ys:noteOn, ys:noteKind).
        Expressions on a leaf / anydata / container / list first in the node's own context (its siblings),
        then over the whole class tree; a 'when' on a uses / augment / case over the class tree, guarded by
        the nodes it contributes."""
        conv, g = self.conv, self.graph
        conv.ex = Namespace(base)
        view = Graph()
        for p in work.subjects(RDF.type, OWL.ObjectProperty):
            view.add((p, RDF.type, OWL.ObjectProperty))
        for p, d in work.subject_objects(YS.rawDomain):
            view.add((p, RDFS.domain, d))
        for p, r in work.subject_objects(YS.rawRange):
            view.add((p, RDFS.range, r))
        conv.graph = view
        conv.identity_resolver = IdentityResolver(conv.resolver.modules)
        conv.class_paths = {str(cp): URIRef(base + str(cp)[1:]) for n, cp in g.subject_objects(YS.classPath)
                            if (n, YS.keyword, Literal("container")) in g or (n, YS.keyword, Literal("list")) in g}
        split: Dict[Tuple[str, str], str] = {}
        for n, pn in work.subject_objects(YS.propName):
            name = str(g.value(n, YS.name))
            if str(pn) != name:
                kind = "object" if (URIRef(base + str(pn)), RDF.type, OWL.ObjectProperty) in work else "datatype"
                split[(name, kind)] = str(pn)
        conv.leaf_kind_split = split
        out = Graph()
        count = [0]

        def emit(owner: URIRef, note_on: URIRef, kw: str, expr: str, cond: Optional[str], guard: str,
                 message: str, w: Any) -> None:
            x = BNode()
            count[0] += 1
            out.add((x, RDF.type, YS.XPathConstraint))
            out.add((x, YS["index"], Literal(count[0])))
            if cond is None:
                out.add((x, YS.noteOn, note_on))
                out.add((x, YS.noteKind, Literal(kw)))
                out.add((x, YS.expression, Literal(expr)))
                return
            out.add((x, YS.owner, owner))
            out.add((x, YS.condition, Literal(cond)))
            out.add((x, YS.guard, Literal(guard)))
            out.add((x, YS.message, Literal(message)))
            out.add((x, YS.expression, Literal(f"{kw} {expr}")))
            tag = w.search_one("error-app-tag")
            if tag is not None:
                out.add((x, YS.errorAppTag, Literal(tag.arg)))

        def class_tree(w: Any, ctx: Any) -> Optional[str]:
            try:
                return XPathToSparql(" ".join(w.arg.split()), ClassTreeXPathEnv(conv, w), ctx).translate()
            except XPathToSparql.Unsupported:
                return None

        groups: Dict[int, Any] = {}
        for n in sorted(g.subjects(RDF.type, YS.SchemaNode), key=lambda n: str(g.value(n, YS.provPath) or "")):
            c = self._stmts[n]
            dp = g.value(n, YS.dataParent)
            if c.keyword in ("choice", "case") or dp is None:
                continue
            ppath = str(g.value(dp, YS.classPath))
            parent_uri = URIRef(base + ppath[1:])
            owner_parent = URIRef(f"{parent_uri}/shape")
            is_leaf = c.keyword in ("leaf", "leaf-list", "anydata", "anyxml")
            if is_leaf:
                prop = URIRef(base + str(work.value(n, YS.propName)))
                named = work.value(n, YS.valueShape) != Literal("leafref")
                guard, owner = f"$this <{prop}> ?cur .", owner_parent
                note_on = URIRef(f"{parent_uri}/shape.{work.value(n, YS.propName)}") if named else owner
                pred = prop
            else:
                cpath = str(g.value(n, YS.classPath))
                uri = URIRef(base + cpath[1:])
                pred = conv._child_link(ppath, cpath)
                guard, owner = f"?p <{pred}> $this .", URIRef(f"{uri}/shape")
                note_on = owner
            for w in [x for x in c.substmts if x.keyword in ("must", "when") and x.arg]:
                expr = " ".join(w.arg.split())
                err = w.search_one("error-message")
                message = err.arg if err is not None else (
                    f"YANG {w.keyword} on {c.arg}: " + ("must hold" if w.keyword == "must" else "node exists only when")
                    + f" {expr}")
                cond = None
                try:
                    ctx = (XNode("?cur", "$this", "PARENT", True, prop, c.arg) if is_leaf
                           else XNode("$this", "?p", "CTX", name=c.arg))
                    cond = XPathToSparql(expr, SiblingXPathEnv(conv, c, w), ctx).translate()
                    g_guard = guard
                except XPathToSparql.Unsupported:
                    if is_leaf:
                        cond, g_guard = class_tree(w, XNode("?cur", "$this", ppath, True, prop, c.arg)), guard
                    else:
                        env = ClassTreeXPathEnv(conv, w)
                        cond, g_guard = class_tree(w, XNode("$this", None, cpath, name=env.name_of(cpath))), ""
                emit(owner, note_on, w.keyword, expr, cond, g_guard, message, w)
            # what this node contributes to a uses / augment / case with a 'when' landing on its class
            if c.keyword in ("container", "list") or is_leaf:
                holders = []
                base_uses = getattr(self._stmts[dp], "i_uses", None) or []
                for u in getattr(c, "i_uses", None) or []:
                    if not any(u is b for b in base_uses) and u.search_one("when") is not None:
                        holders.append((u, "uses"))
                x = c
                while x is not None and (x is c or x.keyword in ("choice", "case")):
                    aug = getattr(x, "i_augment", None)
                    if aug is not None and aug.search_one("when") is not None:
                        holders.append((aug, "augment"))
                    if x.keyword == "case" and x.search_one("when") is not None:
                        holders.append((x, "case"))
                    x = conv._schema_up(x)
                for h, kind in holders:
                    e = groups.setdefault(id(h), (h, kind, ppath, owner_parent, set(), set()))
                    (e[4] if is_leaf else e[5]).add((str(g.value(n, YS.classPath) or ""), pred))
                    if c.keyword == "list":
                        e[4].add(("", URIRef(f"{base}has_{c.arg}")))
        for h, kind, ppath, owner, leaves, links in groups.values():
            alts = [f"{{ $this <{u}> ?contributed }}" for _, u in sorted(links)] + \
                   [f"{{ $this <{u}> ?contributed }}" for u in sorted({u for _, u in leaves}, key=str)]
            for w in h.search("when"):
                expr = " ".join(w.arg.split())
                env = ClassTreeXPathEnv(conv, w)
                cond = class_tree(w, XNode("$this", None, ppath, name=env.name_of(ppath)))
                emit(owner, owner, "when", expr, cond, " UNION ".join(alts),
                     f"YANG when on {kind} {h.arg}: its nodes exist only when {expr}", w)
        return out

    def _unique(self, lst: Any, n: BNode, ui: int, u: Any) -> None:
        """A list's unique statement (7.8.3): each descendant schema node identifier as its steps (the
        container / list nodes on the way, then the leaf; choice / case steps are flattened). Left out when
        a step is not found or the last is not a leaf (yang4owl.py does not enforce it then)."""
        comps = []
        for nodeid in u.arg.split():
            steps, cur = [], lst
            names = [s.split(":")[-1] for s in nodeid.split("/") if s]
            for i, step in enumerate(names):
                child = self.conv._schema_child(cur, step)
                if child is None or (i == len(names) - 1 and child.keyword not in ("leaf", "leaf-list")):
                    return
                if i == len(names) - 1 or child.keyword in ("container", "list"):
                    steps.append(child)
                cur = child
            comps.append(steps)
        g = self.graph
        un = BNode()
        g.add((n, YS.unique, un))
        g.add((un, YS["index"], Literal(ui)))
        g.add((un, YS.arg, Literal(" ".join(u.arg.split()))))
        for ci, steps in enumerate(comps):
            cn = BNode()
            g.add((un, YS.component, cn))
            g.add((cn, YS["index"], Literal(ci)))
            for si, st in enumerate(steps):
                sn = BNode()
                g.add((cn, YS.step, sn))
                g.add((sn, YS["index"], Literal(si)))
                g.add((sn, YS.node, self._node(st)))

    def _context(self, c: Any) -> Tuple[bool, bool, List[Any]]:
        """Where a node lands on its class (the nearest container / list, or the module): whether a uses or
        augment with a 'when' brought it there (7.21.5: it exists only while that holds), whether a top-level
        augment did (converted after its class, by yang4owl.py's augment pass), and the cases it sits in on
        that class, innermost first."""
        under_when = late = False
        cases: List[Any] = []
        x = c
        while True:
            aug = getattr(x, "i_augment", None)
            if aug is not None:
                under_when = under_when or aug.search_one("when") is not None
                late = late or aug.parent.keyword in ("module", "submodule")
            if x.keyword == "case" and x is not c:
                cases.append(x)
            up = self.conv._schema_up(x)
            if up is None or up.keyword not in ("choice", "case"):
                break
            x = up
        base = getattr(up, "i_uses", None) or []
        for u in getattr(c, "i_uses", None) or []:
            if not any(u is b for b in base) and u.search_one("when") is not None:
                under_when = True
        return under_when, late, cases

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
            if c.keyword in ("action", "notification") and parent_node is not None:
                mod = self._augment_module(c) or self.conv._class_path(parent).split("/")[1]
                self._operation(c, mod, data_parent if parent.keyword in ("choice", "case") else parent_node)
                continue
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
            for kw, pred in (("mandatory", YS.mandatory), ("min-elements", YS.minElements),
                             ("max-elements", YS.maxElements), ("presence", YS.presence)):
                x = c.search_one(kw)
                if x is not None:
                    g.add((n, pred, Literal(x.arg)))
            for kw, pred in (("description", YS.description), ("status", YS.status), ("ordered-by", YS.orderedBy)):
                s = c.search_one(kw)
                if s is not None and s.arg:
                    g.add((n, pred, Literal(s.arg)))
            if c.keyword == "choice" and c.search_one("default") is not None:
                g.add((n, YS.defaultCase, Literal(f"{c.arg}: {c.search_one('default').arg}")))
            for kw, pred in (("when", YS.when), ("if-feature", YS.ifFeature)):
                for s in c.search(kw):
                    g.add((n, pred, Literal(_norm(s.arg))))
            mod = self._augment_module(c)
            if mod is not None:
                g.add((n, YS.augmentModule, Literal(mod)))
            under_when, late, cases = self._context(c)
            if under_when:
                g.add((n, YS.underWhen, Literal(True)))
            if late:
                g.add((n, YS.lateAugment, Literal(True)))
            for i, case in enumerate(cases):
                g.add((n, YS.inCaseAll, self._node(case)))
                if i == 0:
                    g.add((n, YS.inCase, self._node(case)))
            self._extension_uses(c, n)
            if c.keyword in ("leaf", "leaf-list"):
                self._leaf_facts(c, n)
            if c.keyword == "list":
                k = c.search_one("key")
                for i, kname in enumerate(k.arg.split() if k is not None else []):
                    kn = BNode()
                    g.add((n, YS.key, kn))
                    g.add((kn, YS["index"], Literal(i)))
                    g.add((kn, YS.name, Literal(kname)))
                    leaf = self.conv._schema_child(c, kname.split(":")[-1], leaf_only=True)
                    if leaf is not None:
                        g.add((kn, YS.leaf, self._node(leaf)))
            for ui, u in enumerate(c.search("unique") if c.keyword == "list" else []):
                self._unique(c, n, ui, u)
            if c.keyword in ("container", "list"):
                for u in self._landing_uses(c):
                    if getattr(u, "i_grouping", None) is not None:
                        g.add((n, YS.usesGrouping, self._grouping(u.i_grouping)))
            self._walk(c, n, n if c.keyword in ("container", "list") else data_parent)


SKOLEM = "urn:yang4owl:bnode:"


def _run_phases(work: Graph, rules: List[Path], base: Literal, out: Graph) -> None:
    """Run rule files in phases by the first digit of the file name over `work`; each phase sees what
    earlier phases produced. *.rq CONSTRUCT results go into `work` and `out` after the whole phase; *.ru
    SPARQL Updates change `work` in turn (their inserts are copied to `out`, their deletes removed)."""
    for phase in sorted({r.name[0] for r in rules}):
        new = Graph()
        for rq in (r for r in rules if r.name[0] == phase and r.suffix == ".rq"):
            for t in work.query(rq.read_text(encoding="utf-8"), initBindings={"base": base}):
                new.add(t)
        for t in new:
            work.add(t)
            out.add(t)
        for ru in (r for r in rules if r.name[0] == phase and r.suffix == ".ru"):
            before = set(work)
            work.update(ru.read_text(encoding="utf-8"), initBindings={"base": base})
            after = set(work)
            for t in after - before:
                out.add(t)
            for t in before - after:
                out.remove(t)


def _deskolemize(g: Graph) -> Graph:
    """Rules name the blank nodes they share across solutions with urn:yang4owl:bnode:<key> IRIs (a shape
    built by several rules, list cells); these become blank nodes, one per IRI."""
    bnodes: Dict[str, BNode] = {}

    def de(x: Any) -> Any:
        if isinstance(x, URIRef) and str(x).startswith(SKOLEM):
            return bnodes.setdefault(str(x), BNode())
        return x
    out = Graph()
    for t in g:
        out.add(tuple(de(x) for x in t))
    return out


def run_rules(schema: Graph, base_uri: str, raw: bool = False, xpath: Optional[Any] = None):
    """(TBox, SHACL) from the YANG schema graph (?base bound to the ontology namespace). The TBox rules
    (rules/*) run first, in phases by the first digit of the file name, each over the schema graph plus
    everything earlier phases made (0x: per-leaf kind and type facts; 1x: names and classes; ...; 6x:
    module-level definitions; 8x: the pragmatics overlay; 9x: what needs all of it, e.g. shared domains).
    Then the SHACL rules (rules/shacl/*), in phases the same way, over the schema graph, the TBox and the
    SHACL so far. *.rq files are CONSTRUCT rules, *.ru files SPARQL Updates (the overlay, which also
    removes facts); raw leaves out *pragmatics*. The ys: facts the phases hand on (ys:kind, ys:rawDomain,
    ...) are dropped from both results. xpath(work, base): facts to add between the two (must / when, see
    YangSchemaGraphBuilder.xpath_facts)."""
    base = Literal(base_uri.rstrip("/") + "/")
    work = Graph()
    for t in schema:
        work.add(t)

    def files(d: Path) -> List[Path]:
        return sorted(r for r in d.iterdir()
                      if r.suffix in (".rq", ".ru") and not (raw and "pragmatics" in r.name))
    tbox, shacl = Graph(), Graph()
    _run_phases(work, files(RULES), base, tbox)
    if xpath is not None:
        for t in xpath(work, str(base)):
            work.add(t)
    shacl_dir = RULES / "shacl"
    if shacl_dir.is_dir():
        _run_phases(work, files(shacl_dir), base, shacl)

    def clean(g: Graph) -> Graph:
        out = Graph()
        for t in g:
            if not str(t[1]).startswith(str(YS)) and t not in schema:
                out.add(t)
        return _deskolemize(out)
    return clean(tbox), clean(shacl)


def build(yang_dir: str, main_module: str, base_uri: str, features: Optional[Dict[str, Set[str]]] = None,
          raw: bool = False):
    """(TBox, SHACL, YANG schema graph) for a staged YANG directory."""
    builder = YangSchemaGraphBuilder(yang_dir, main_module, features)
    schema = builder.build()
    tbox, shacl = run_rules(schema, base_uri, raw, builder.xpath_facts)
    return tbox, shacl, schema


def build_from_root(yang_root: str, layer: Optional[int], only: Optional[List[str]], main_module: str,
                    base_uri: str, features: Optional[Dict[str, Set[str]]] = None, raw: bool = False):
    """Stage a layered root as yang4owl.py does, then build."""
    with tempfile.TemporaryDirectory(prefix="yang4owl-rules-") as tmp:
        stage_yang_root(Path(yang_root), layer, only, Path(tmp))
        return build(tmp, only[0] if only else main_module, base_uri, features, raw)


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
    ap.add_argument("--raw", action="store_true", help="leave out the pragmatics overlay (as yang4owl.py --raw)")
    args = ap.parse_args()
    logging.getLogger("yang4owl").setLevel(logging.WARNING)
    features = None
    if args.features:
        features = {}
        for spec in args.features:
            mod, _, names = spec.partition(":")
            features.setdefault(mod, set()).update(n for n in names.split(",") if n)
    layer = None if str(args.layer).lower() == "all" else int(args.layer)
    out, shacl, schema = build_from_root(args.yang_root, layer, args.only, args.modules, args.base_uri, features,
                                         args.raw)
    out.serialize(args.output, format="turtle")
    shacl.serialize(str(Path(args.output).with_suffix(".shacl")), format="turtle")
    if args.yang_schema_graph:
        schema.serialize(args.yang_schema_graph, format="turtle")
    print(f"{len(out)} TBox + {len(shacl)} SHACL triples from {len(list(RULES.rglob('*.r[qu]')))} rules ({len(schema)} YANG schema graph triples)")


if __name__ == "__main__":
    main()
