# Phase 8: the pragmatics overlay (yang4owl.py Steps 13-14; left out with --raw). Not derived from YANG:
# properties the ABox and the connectivity enricher use. A SPARQL Update over the rule layer's working
# graph, before phase 9: domains and ranges go in as ys:rawDomain / ys:rawRange, so they are unified like
# the derived ones.
PREFIX ys:   <urn:yang4owl:schema#>
PREFIX owl:  <http://www.w3.org/2002/07/owl#>
PREFIX rdf:  <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
PREFIX xsd:  <http://www.w3.org/2001/XMLSchema#>

# component-ref is used across the inventory (draft-18 made it a core grouping): no domain.
DELETE { ?componentRef ys:rawDomain ?d }
WHERE {
  BIND(IRI(CONCAT(STR(?base), "component-ref")) AS ?componentRef)
  ?componentRef ys:rawDomain ?d .
} ;

INSERT {
  ?logical a owl:ObjectProperty, owl:SymmetricProperty ;
      rdfs:label "logically connected to"^^xsd:string ;
      rdfs:comment "A direct logical relationship between an edge active element (e.g., ONT) and a core active element (e.g., OLT), bypassing physical cabling."^^xsd:string .
  ?rank a owl:DatatypeProperty ; rdfs:label "rank" ; ys:rawRange xsd:integer .

  # Passive devices (ATBs, enclosures) and network elements referenced from the four cable ends.
  ?deviceRef a owl:ObjectProperty ; rdfs:label "device-ref" ;
      rdfs:comment "Reference to a passive device (e.g. ATB or Enclosure)." ;
      ys:rawRange ?passiveDevice ; ys:rawDomain ?end1, ?end2, ?end3, ?end4 .
  ?neRef a owl:ObjectProperty ; rdfs:label "ne-ref" ;
      ys:rawRange ?networkElement ; ys:rawDomain ?end1, ?end2, ?end3, ?end4 .
  ?componentRef a owl:ObjectProperty ; rdfs:label "component-ref" ; ys:rawRange ?component .

  # Step 14: RDF-star shortcut properties (materialised by the ABox connectivity enricher).
  ?up a owl:ObjectProperty ; rdfs:label "has upstream device" ;
      rdfs:comment "Materialised shortcut: device at Z-end of a cable -> device at A-end (upstream). Annotated via RDF-star with ex:viaCable and ex:cableRole. Enables: ?device ex:hasUpstreamDevice+ ?odf ." .
  ?down a owl:ObjectProperty ; rdfs:label "has downstream device" ;
      rdfs:comment "Inverse of ex:hasUpstreamDevice." ; owl:inverseOf ?up .
  ?via a owl:ObjectProperty ; rdfs:label "via cable" ;
      rdfs:comment "RDF-star annotation on ex:hasUpstreamDevice: the physical cable realising this hop." .
  ?role a owl:ObjectProperty ; rdfs:label "cable role" ;
      rdfs:comment "RDF-star annotation on ex:hasUpstreamDevice: role/tier of the cable. Priority ascending: internal=0, drop=1, access=2, branch=3, aggregation=4, distribution=5, trunk=6." .
  ?priority a owl:DatatypeProperty ; rdfs:label "role priority" ; ys:rawRange xsd:integer ;
      rdfs:comment "Numeric priority for cable role used in upstream-ascending traversal filter. Matches CABLE_RANK_MAP: internal=0, drop=1, access=2, branch=3, aggregation=4, distribution=5, trunk=6." .
}
WHERE {
  BIND(CONCAT(STR(?base), "ietf-network-inventory/network-inventory/") AS ?ni)
  BIND(IRI(CONCAT(STR(?base), "logicallyConnectedTo")) AS ?logical)
  BIND(IRI(CONCAT(STR(?base), "rank")) AS ?rank)
  BIND(IRI(CONCAT(STR(?base), "device-ref")) AS ?deviceRef)
  BIND(IRI(CONCAT(STR(?base), "ne-ref")) AS ?neRef)
  BIND(IRI(CONCAT(STR(?base), "component-ref")) AS ?componentRef)
  BIND(IRI(CONCAT(STR(?base), "hasUpstreamDevice")) AS ?up)
  BIND(IRI(CONCAT(STR(?base), "hasDownstreamDevice")) AS ?down)
  BIND(IRI(CONCAT(STR(?base), "viaCable")) AS ?via)
  BIND(IRI(CONCAT(STR(?base), "cableRole")) AS ?role)
  BIND(IRI(CONCAT(STR(?base), "rolePriority")) AS ?priority)
  BIND(IRI(CONCAT(?ni, "passive-device")) AS ?passiveDevice)
  BIND(IRI(CONCAT(?ni, "network-elements/network-element")) AS ?networkElement)
  BIND(IRI(CONCAT(?ni, "network-elements/network-element/components/component")) AS ?component)
  BIND(IRI(CONCAT(?ni, "cable/a-end")) AS ?end1)
  BIND(IRI(CONCAT(?ni, "cable/z-end")) AS ?end2)
  BIND(IRI(CONCAT(?ni, "cable/child-cable/a-end")) AS ?end3)
  BIND(IRI(CONCAT(?ni, "cable/child-cable/z-end")) AS ?end4)
} ;

# The cable roles the ABox uses (CABLE_RANK_MAP): identities (class + individual) with their tier, under
# the YANG cable-role identity and the YANG role each refines (CABLE_ROLE_YANG_IDENTITY), when present.
INSERT {
  ?r a owl:Class, owl:NamedIndividual ; rdfs:label ?name ; rdfs:comment ?comment ; ?priority ?tier .
}
WHERE {
  VALUES (?name ?tier ?yang) {
    ("internal-cable" 0 "") ("drop-cable" 1 "") ("access-cable" 2 "access") ("branch-cable" 3 "branch")
    ("aggregation-cable" 4 "aggregation") ("distribution-cable" 5 "distribution") ("trunk-cable" 6 "trunk")
  }
  BIND(IRI(CONCAT(STR(?base), "rolePriority")) AS ?priority)
  BIND(IRI(CONCAT(STR(?base), "identity/ietf-nwi-passive-inventory/", ?name)) AS ?r)
  BIND(CONCAT("Pragmatic cable role (tier ", STR(?tier), " in CABLE_RANK_MAP)",
              IF(?yang != "", CONCAT("; refines YANG identity ", ?yang, "."), "; no YANG cable-role identity.")) AS ?comment)
} ;

INSERT { ?r rdfs:subClassOf ?sup ; a ?sup . }
WHERE {
  VALUES (?name ?supName) {
    ("internal-cable" "cable-role") ("drop-cable" "cable-role") ("access-cable" "cable-role")
    ("branch-cable" "cable-role") ("aggregation-cable" "cable-role") ("distribution-cable" "cable-role")
    ("trunk-cable" "cable-role") ("access-cable" "access") ("branch-cable" "branch")
    ("aggregation-cable" "aggregation") ("distribution-cable" "distribution") ("trunk-cable" "trunk")
  }
  BIND(CONCAT(STR(?base), "identity/ietf-nwi-passive-inventory/") AS ?ns)
  BIND(IRI(CONCAT(?ns, ?name)) AS ?r)
  BIND(IRI(CONCAT(?ns, ?supName)) AS ?sup)
  ?sup a owl:Class .
}
