"""Spike noka-71p.1: compare pyang's validated schema tree with the tree yang4owl.py resolves itself.

For each conversion the test suite runs, the modules are staged exactly as yang4owl.py stages them, then:

  A. pyang: ctx.features set as --features does, ctx.validate(), prune() on every module, walk i_children.
  B. yang4owl: YANGToOWL._build_core() with its node handlers wrapped, recording every schema node it
     converts, as it stands after the converter's own uses / refine / augment / deviation / if-feature work.

Nodes are keyed by their data path in local names (choice and case left out, as in the converter's
provenance); for each node the explicit properties that refine / deviate / if-feature can change are
compared, plus the typedef chain each leaf's type resolves through.

Run from the repository root:  venv/bin/python study_notes/pyang-spike/compare_trees.py [--json OUT]
"""
import argparse
import json
import logging
import shutil
import sys
import tempfile
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from yang4owl import YANGToOWL, stage_yang_root  # noqa: E402

from pyang import context, repository  # noqa: E402

FIXTURES = REPO / "tests" / "fixtures" / "yang"
FT = "feature-test"

# (name, --only modules or None for --layer all, --features dict or None, root: 'repo' | 'fixtures' | 'archived')
CASES = [
    ("combined", None, None, "repo"),
    ("network-topology", ["ietf-network-topology@2018-02-26.yang"], None, "repo"),
    ("simap", ["ietf-simap-topology.yang", "ietf-simap-features.yang"], None, "repo"),
    ("archived-vpn", ["ietf-l2vpn-ntw@2022-09-20.yang", "ietf-l2vpn-svc@2018-10-09.yang"], None, "archived"),
    ("fx-structure", ["structure-test.yang"], None, "fixtures"),
    ("fx-misc", ["misc-test.yang"], None, "fixtures"),
    ("fx-facets", ["facets-test.yang"], None, "fixtures"),
    ("fx-xpath", ["xpath-test.yang"], None, "fixtures"),
    ("fx-deviations", ["dev-dev.yang"], None, "fixtures"),
    ("fx-dev-target-alone", ["dev-target.yang"], None, "fixtures"),
    ("fx-features-all", [f"{FT}.yang"], None, "fixtures"),
    ("fx-features-fast", [f"{FT}.yang"], {FT: {"fast"}}, "fixtures"),
    ("fx-features-fast+turbo", [f"{FT}.yang"], {FT: {"fast", "turbo"}}, "fixtures"),
    ("fx-features-turbo", [f"{FT}.yang"], {FT: {"turbo"}}, "fixtures"),
    ("fx-features-slow", [f"{FT}.yang"], {FT: {"slow"}}, "fixtures"),
    ("fx-features-none", [f"{FT}.yang"], {FT: set()}, "fixtures"),
]

DATA = ("container", "list", "leaf", "leaf-list", "anydata", "anyxml")
OPS = ("rpc", "action", "notification")
SINGLE = ("mandatory", "config", "presence", "min-elements", "max-elements", "units", "ordered-by", "key", "when")
MULTI = ("default", "must", "unique", "if-feature")


# ------------------------------------------------------------------ staging (as tests/conftest.py)

def make_roots(tmp: Path):
    roots = {"repo": REPO / "yang"}
    fx = tmp / "fixtures-root"
    (fx / "common").mkdir(parents=True)
    for name in ("ietf-routing-types@2017-12-04.yang", "ietf-yang-types@2013-07-15.yang",
                 "ietf-inet-types@2013-07-15.yang"):
        shutil.copy(sorted([*(REPO / "yang").glob(f"*/{name}"), *(REPO / "yang").glob(f"*/archive/{name}")])[0], fx / "common" / name)
    shutil.copytree(FIXTURES / "layer1-fixtures", fx / "layer1-fixtures")
    roots["fixtures"] = fx
    ar = tmp / "archived-root"
    for d in sorted(p for p in (REPO / "yang").iterdir() if p.is_dir()):
        (ar / d.name).mkdir(parents=True)
        for f in sorted(d.glob("*.yang")) + sorted(d.glob("archive/*.yang")):
            shutil.copy(f, ar / d.name / f.name)
    roots["archived"] = ar
    return roots


# ------------------------------------------------------------------ shared property extraction

def local(arg):
    return (arg or "").split(":")[-1]


def props(s):
    out = {}
    t = s.search_one("type")
    if t is not None:
        out["type"] = local(t.arg)
    for kw in SINGLE:
        x = s.search_one(kw)
        if x is not None:
            out[kw] = " ".join(x.arg.split()) if kw == "key" else x.arg
    for kw in MULTI:
        xs = sorted(" ".join((x.arg or "").split()) for x in s.search(kw))
        if xs:
            out[kw] = xs
    return out


# ------------------------------------------------------------------ A. pyang's validated tree

def pyang_tree(staged: Path, features):
    ctx = context.Context(repository.FileRepository(str(staged)))
    if features:
        ctx.features = {m: sorted(f) for m, f in features.items()}
    mods = []
    for f in sorted(staged.glob("*.yang")):
        m = ctx.add_module(f.name, f.read_text(encoding="utf-8"))
        if m is not None:
            mods.append(m)
    ctx.validate()
    for m in mods:
        if m.keyword == "module":
            m.prune()
    errors = [f"{p.ref}:{p.line} {tag}" for p, tag, _ in ctx.errors
              if tag not in ("UNUSED_IMPORT", "LONG_LINE") and not tag.startswith("WUNUSED")]

    nodes, risky = {}, set()

    def chain(t):
        out = []
        while t is not None and getattr(t, "i_typedef", None) is not None:
            td = t.i_typedef
            scoped = td.parent.keyword not in ("module", "submodule")
            out.append(f"{'(local)' if scoped else td.i_module.i_modulename}:{td.arg}")
            t = td.search_one("type")
        return out

    def walk(node, path):
        for c in getattr(node, "i_children", []) or []:
            if c.keyword in OPS:
                continue
            if c.keyword in ("choice", "case"):
                if c.keyword == "choice":
                    nodes.setdefault((path + "/" + c.arg + "?choice"), []).append(props(c))
                walk(c, path)
                continue
            if c.keyword not in DATA:
                continue
            p = f"{path}/{c.arg}"
            rec = props(c)
            if c.keyword in ("leaf", "leaf-list"):
                t = c.search_one("type")
                rec["typedefs"] = chain(t)
                last = t
                while getattr(last, "i_typedef", None) is not None:
                    last = last.i_typedef.search_one("type")
                if last.arg == "identityref":
                    rec["idbases"] = sorted(f"{b.i_identity.i_module.i_modulename}:{b.i_identity.arg}"
                                            for b in last.search("base") if getattr(b, "i_identity", None))
                # coverage: a type written in another module (grouping / typedef) that names a typedef or
                # identity without a prefix -- the scoping case the brief asks to check
                if t.i_module.i_modulename != c.i_module.i_modulename and (
                        (":" not in t.arg and t.arg not in YANGToOWL.YANG_BUILTINS)
                        or (last.arg == "identityref" and any(":" not in b.arg for b in last.search("base")))):
                    risky.add(p)
            nodes.setdefault(p + "?" + c.keyword, []).append(rec)
            walk(c, p)

    for m in mods:
        if m.keyword == "module":
            walk(m, "")
    return nodes, errors, risky


# ------------------------------------------------------------------ B. the converter's own resolution

def converter_tree(staged: Path, main: str, features):
    seen = {}
    conv = YANGToOWL(str(staged), "http://www.huawei.com/ontology", features=features)
    conv.leaf_kind_split = {}

    def names(prov):
        return [seg.split("?")[0].split(":")[-1] for seg in prov.split("/") if "?" in seg]

    def kws(prov):
        return [seg.split("?")[1] for seg in prov.split("/") if "?" in seg]

    def record(stmt, parent_prov, kw=None):
        if any(k in OPS + ("input", "output") for k in kws(parent_prov or "")):
            return
        kw = kw or stmt.keyword
        base = "/".join(names(parent_prov or ""))
        p = ("/" + base if base else "") + "/" + stmt.arg + "?" + kw
        rec = props(stmt)
        if kw in ("leaf", "leaf-list"):
            ch = conv._type_chain(stmt.search_one("type")) if stmt.search_one("type") is not None else []
            tds = []
            for t in ch:
                hit = conv._lookup_typedef(t)
                if hit is not None:
                    tds.append(f"{hit[0]}:{hit[1]}")
                elif t.arg not in YANGToOWL.YANG_BUILTINS:
                    tds.append(f"?unresolved:{t.arg}")
            rec["typedefs"] = tds
            if ch and ch[-1].arg == "identityref":
                rec["idbases"] = sorted("{}:{}".format(*str(conv._get_identity_uri(b, b.arg)).split("/identity/")[1].split("/"))
                                        for b in ch[-1].search("base"))
        # a path can be converted more than once (e.g. a grouping used twice at one place): keep every record
        seen.setdefault(p, []).append(rec)

    def wrap(name, kw=None, prov_pos=3):
        orig = getattr(YANGToOWL, name)

        def w(self, stmt, *a, **k):
            if self is conv:
                pp = k.get("parent_prov", a[prov_pos - 1] if len(a) >= prov_pos else "")
                record(stmt, pp, kw)
            return orig(self, stmt, *a, **k)
        return orig, w

    patches = {}
    for name in ("_process_container", "_process_list", "_process_leaf", "_process_anydata"):
        patches[name] = wrap(name)
    patches["_process_choice"] = wrap("_process_choice", "choice")
    for name, (_, w) in patches.items():
        setattr(YANGToOWL, name, w)
    try:
        conv._build_core(main)
    finally:
        for name, (orig, _) in patches.items():
            setattr(YANGToOWL, name, orig)
    return seen


# ------------------------------------------------------------------ comparison

def canon(recs):
    return Counter(json.dumps(r, sort_keys=True) for r in recs)


def compare(a, b):
    only_a = sorted(set(a) - set(b))
    only_b = sorted(set(b) - set(a))
    differ = []
    for p in sorted(set(a) & set(b)):
        ca, cb = canon(a[p]), canon(b[p])
        if ca != cb:
            differ.append((p, [json.loads(x) for x in sorted(ca - cb)], [json.loads(x) for x in sorted(cb - ca)],
                           len(a[p]), len(b[p])))
    return only_a, only_b, differ


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", help="write the full differences as JSON here")
    ap.add_argument("--case", action="append", help="only these case names")
    args = ap.parse_args()
    logging.disable(logging.CRITICAL)
    report = {}
    with tempfile.TemporaryDirectory(prefix="spike-") as tmpd:
        tmp = Path(tmpd)
        roots = make_roots(tmp)
        for name, only, feats, root in CASES:
            if args.case and name not in args.case:
                continue
            staged = tmp / f"staged-{name}"
            stage_yang_root(roots[root], None, only, staged)
            main_mod = only[0] if only else "ietf-ni-location.yang"
            a, errors, risky = pyang_tree(staged, feats)
            b = converter_tree(staged, main_mod, feats)
            only_a, only_b, differ = compare(a, b)
            report[name] = {"pyang_nodes": len(a), "converter_nodes": len(b), "pyang_errors": errors, "scoping_cases": sorted(risky),
                            "only_pyang": only_a, "only_converter": only_b,
                            "differ": [{"path": p, "pyang": x, "converter": y, "n_pyang": na, "n_converter": nb}
                                       for p, x, y, na, nb in differ]}
            print(f"{name:24} pyang {len(a):5}  conv {len(b):5}  only-pyang {len(only_a):4}  "
                  f"only-conv {len(only_b):4}  differ {len(differ):4}  scoping-cases {len(risky):3}  pyang-errors {len(errors)}")
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
