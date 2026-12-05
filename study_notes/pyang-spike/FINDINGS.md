# Spike noka-71p.1: pyang's validated tree vs yang4owl.py's own resolution

Stage 1 of `study_notes/yang4owl-pipeline-options.html` (option 3). Question: if yang4owl.py walked
pyang's validated tree (`ctx.features`, `ctx.validate()`, `prune()`, `i_children`) instead of resolving
uses / refine / augment / deviation / if-feature itself, would it see the same schema?

Tool: `compare_trees.py` (this folder). It stages the modules exactly as the converter does, builds
(A) pyang's validated, pruned tree and (B) the nodes the converter actually converts, recorded by wrapping
its `_process_container / _list / _leaf / _anydata / _choice` handlers during `_build_core()`. Nodes are keyed
by their data path in local names (choice and case left out, as in the converter's provenance). For each node it
compares the explicit properties that refine / deviate / if-feature can change (type, mandatory, config,
presence, min/max-elements, units, ordered-by, key, when, default, must, unique, if-feature), the whole
typedef chain of each leaf type (module:name per step) and identityref bases (module:name).

```bash
venv/bin/python study_notes/pyang-spike/compare_trees.py [--json out.json] [--case NAME]
```

Runs in about a second. Baseline commit 30b707d (converter unchanged since 76824b5).

## Result

16 conversions: the combined ontology, network-topology, SIMAP (topology + features), the archived VPN
models, and 12 fixture runs (structure, misc, facets, xpath, deviations, deviation target alone, six
`--features` sets). 1,422 nodes on the pyang side, 1,421 on the converter side.

**Same nodes and the same properties everywhere, apart from the four findings below.** No pyang errors on
any input.

| # | Finding | Where | Class |
|---|---|---|---|
| 1 | A feature whose own `if-feature` is false is still supported in pyang | fx-features-turbo: `/c/f3` | pyang gap |
| 2 | pyang copies a `uses`' `when` onto every node the uses adds | fx-structure: `/top/cond-ep/{id,mtu,opts}` | deliberate choice (representation) |
| 3 | After `validate()`, `i_module` of a node from a grouping is the *using* module | 74/394 combined nodes, 79/779 VPN | converter choice + switch hazard |
| 4 | `prune()` is required | fx-features-fast: 4 nodes | confirms the brief |

### 1. Dependent features (pyang gap)

`feature turbo { if-feature fast; }` with `--features feature-test:turbo`. RFC 7950 7.20.1: a feature
whose `if-feature` is false is not supported, so `turbo` is off and `leaf f3 { if-feature "slow or turbo"; }`
is removed. The converter does this (`_feature_supported` checks the feature's own `if-feature`s;
`test_if_feature[turbo-without-fast]` pins it). pyang's `v_type_if_feature` → `eval_if_feature` only looks
the name up in `ctx.features` / `ctx.exclude_features` and never evaluates the feature's own `if-feature`,
so it keeps `f3`.

**For the switch:** keep the converter's evaluator (`_if_feature_true`, `_feature_supported`, ~45 lines),
compute the supported set to a fixed point over every module, and pass the result into `ctx.features` for
every module (an unlisted module can also depend on a feature that is off). Then pyang prunes the right
nodes. `_apply_features` (the statement walk) can go.

### 2. `when` on a `uses` (representation)

`uses endpoint { when "../raw"; }`. pyang (`v_expand_1_uses`) marks the `when` `i_origin = 'uses'` and appends it
to every top node the grouping adds; `v_xpath` then evaluates it from the uses' parent
(`util.data_node_up`), so the meaning is the RFC's (7.21.5). The converter keeps it on the uses and emits one
contributed-`when` constraint for the group (`_queue_contributed_when`).

**For the switch:** treat a `when` with `i_origin == 'uses'` as the uses' condition, not as each node's own:
group those nodes by `c.i_uses` and keep emitting one constraint, or the SHACL output changes. Augment
`when`s are not copied (nodes carry `i_augment`), so they need no special case.

### 3. `i_module` on grouping nodes (decision + hazard)

RFC 7950 7.13: a grouping's identifiers are bound to the namespace of the module where the `uses` is. pyang
does this: a node copied from a grouping gets `i_module` = the using module. The converter runs on
unvalidated statements, so its provenance uses the *defining* module's prefix, e.g. in the committed
combined output:

    nwi:network-inventory?container/nil:locations?container/nil:location?list/nwi:uuid?leaf

(pyang: `nil:uuid`). 74 of 394 data nodes in the combined model are affected (79 of 779 in the VPN models).

Two consequences:

* **Decision for the owner:** keep the defining module's prefix in `prov:wasDerivedFrom` (read it from
  `c.top`, outputs stay isomorphic) or adopt the RFC namespace (`c.i_module`; the provenance literals of
  those nodes change and the committed outputs must be regenerated). No test reads the prefix itself
  (`test_yang_to_tbox.py` matches provenance by local name), but `test_reproducibility.py` compares the
  committed outputs as graphs, and the README's provenance section shows example strings.
* **Hazard:** `_get_typedef_module` and `_get_stmt_prefix` read `i_module` first. On a validated tree they
  would resolve an unprefixed typedef or identity inside a grouping in the *using* module, which is the
  scoping bug CLAUDE.md warns about. The new walk must take resolution from pyang's own pointers
  (`type.i_typedef`, `base.i_identity`, `i_leafref_ptr`, `uses.i_grouping`) instead of the converter's name
  lookups. pyang gets these right: the 16 scoping cases below agree.

### 4. `prune()` is required

Validation only marks nodes whose `if-feature` is false (`i_not_implemented`). Without `prune()`, `--features
feature-test:fast` leaves `/c/f3`, `/c/fc`, `/c/fc/x` and `/c/rc/gx` (refine-added `if-feature`) in
`i_children`. With it, pyang matches the converter.

## The brief's "check first" items

* **All four deviate kinds:** agree. `dev-dev.yang` (9 deviations: `not-supported` inline / inside a uses / in a
  case, `replace` type, `add` mandatory / max-elements / unique, `delete` units) gives the same tree on both
  sides, and `dev-target` converted alone is untouched in both (pyang applies the deviations of every module
  in the context during `validate()`, `v_reference_deviate`; no `ctx.deviation_modules` needed). Not
  covered: deviations of nodes added by an augment (no fixture has one; the real models use no deviations).
* **Unprefixed typedef / identity references inside groupings:** agree. 16 leaves whose type is written in a
  different module from the node's namespace and names a typedef or identity base without a prefix (8 in the
  combined model, e.g. l2-topology `flags`, `outer-tpid`, `vni-id`; 8 in the VPN models, e.g. `admin-status`,
  `instance-type`): same typedef chain and the same identity bases on both sides. All typedef chains of all
  leaves and the bases of all 27 identityref leaves in the combined model agree too.
* **`--features` semantics** (a listed module supports only the features named, `MODULE:` none, unlisted
  modules all): agree in 5 of 6 feature sets; the sixth is finding 1.

## Not covered by this spike

Things the tree comparison does not look at, for stage 2 to keep in view: inherited `config` / state
(compared in output by `test_state_flags_follow_effective_config`), `when` on augments, leafref targets
(`test_leafref_ranges_are_target_classes`), the `rdfs:subClassOf <grouping>` links (from `c.i_uses`), rpc /
action / notification contents (converted as stubs), and submodule ownership.

## Input for noka-71p.2

* Front end: build `ctx.features` from the converter's feature closure (finding 1), `ctx.validate()`,
  `prune()` each module, walk `i_children`.
* Candidates to delete: `GroupingResolver`, `GroupingContextTracker`, the expansion in
  `_process_uses_in_container`, `_apply_edit`, `_push_edit`, `_add_synthetic_edit`, `_direct_schema_child`,
  `_apply_features`, `_apply_deviations` / `_apply_deviate`, `_grouping_of_uses`, `_augments_of`,
  `_augment_in_uses`, and the augment target search and ordering (`_augment_target_path`,
  `_process_deferred_augmentations`). The augment target is pyang's `i_target_node`.
* Keep: the feature evaluator, `_record_features` / `_annotate_if_feature` (output), uses-`when` as one
  constraint (finding 2).
* Replace name lookups with pyang pointers (finding 3), after the provenance decision.
* Keep `compare_trees.py` as a check while switching: on the new front end, the converter side should
  still match pyang node for node.

## Follow-up: provenance prefix (finding 3) — recommendation

Adopt the RFC namespace (`c.i_module`'s prefix) in `prov:wasDerivedFrom`. Checked:

* pyang, as a schema node identifier: a deviation of `/nwi:network-inventory/nil:locations/nil:location/nwi:uuid`
  fails ("node ietf-network-inventory::uuid is not found"); `.../nil:uuid` is accepted. The current
  strings are not valid YANG paths, and the README describes them as "the exact YANG XPath path".
* Nothing is lost: the defining module stays in the graph through `rdfs:subClassOf <grouping/<module>/<name>>`
  (e.g. `location` ⊑ `grouping/ietf-network-inventory/basic-common-entity-attributes`).
* Cost: at least 122 of 868 provenance literals in the combined output change (segments of grouping
  nodes, e.g. `.../nil:location?list/nwi:alias?leaf` → `nil:alias?leaf`); the committed outputs are
  regenerated once and the README's provenance examples rechecked. The ABox does not use provenance.

## Outcome (noka-71p.2)

The converter now walks pyang's validated tree; 620 lines removed, 286 added (4,941 → 4,611). Gone:
`GroupingResolver`, `GroupingContextTracker`, `_process_uses_in_container`, `_apply_edit` / `_push_edit` /
`_add_synthetic_edit`, `_apply_features`, `_apply_deviations` / `_apply_deviate`, the augment target search
(`_augment_target_path`, `_augment_choice_target`, `_path_is_subsequence`, `_augments_of`, `_augment_in_uses`)
and the three `substmts` finders. Findings 1–4 handled as planned (feature closure into `ctx.features`;
uses-copied `when` / `if-feature` removed from the copies; scoping reads `top`; `prune()`).

Against the committed outputs: SHACL isomorphic, TBox triples unchanged except `prov:wasDerivedFrom` literals
(78 in the combined TBox, 3 / 5 / 8 in the SIMAP ones), which differ only in prefixes (RFC namespace).
`compare_trees.py` agrees node for node except its two known cases (its pyang side has no feature closure and
keeps the copied uses `when`).
