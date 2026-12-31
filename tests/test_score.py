from crm_reconcile.score import score

KEY = {"issues": [
    {"id": "I01", "type": "duplicate", "system": "hubspot", "object": "companies", "seed_keys": ["co-1", "co-1-dup"],
     "fuzzy": False},
    {"id": "I02", "type": "duplicate", "system": "salesforce", "object": "companies",
     "seed_keys": ["co-2", "co-2-dup"], "fuzzy": True},
    {"id": "I03", "type": "field_conflict", "system": "both", "object": "deals", "seed_keys": ["dl-1"],
     "field": "amount"},
    {"id": "I04", "type": "stale", "system": "both", "object": "deals", "seed_keys": ["dl-2"]},
], "decoys": [
    {"id": "D01", "kind": "similar_company_name", "object": "companies", "seed_keys": ["co-1", "co-d1"]},
    {"id": "D02", "kind": "phone_format", "object": "companies", "seed_keys": ["co-3"]},
]}
JUDGE = {"model": "m", "pairs": 2, "calls": 2, "cached": 0, "input_tokens": 600, "output_tokens": 80, "cost": 0.005}


def finding(id_, type_, system, object_, keys, **extra):
    return {"id": id_, "type": type_, "system": system, "object": object_,
            "records": [{"system": system, "id": f"x{k}", "seed_key": k} for k in keys], **extra}


def test_every_planted_issue_found_and_nothing_else_scores_full_marks():
    findings = {"judge": JUDGE, "review": [], "findings": [
        finding("F001", "duplicate", "hubspot", "companies", ["co-1-dup", "co-1"]),
        finding("F002", "duplicate", "salesforce", "companies", ["co-2", "co-2-dup"], fuzzy=True),
        finding("F003", "field_conflict", "both", "deals", ["dl-1", "dl-1"], field="amount"),
        finding("F004", "stale", "both", "deals", ["dl-2"]),
        finding("F005", "unlinked", "both", "companies", ["co-3", "co-3"]),
    ]}
    s = score(findings, KEY)
    assert (s["found"], s["planted"], s["missed"], s["false_flags"], s["decoys_flagged"]) == (4, 4, [], [], [])
    assert s["per_type"]["duplicate"] == {"planted": 2, "found": 2}
    assert s["fuzzy"] == {"planted": 1, "found": 1}
    assert s["links_proposed"] == 1 and s["review"] == 0 and s["judge"] == JUDGE
    assert s["matches"] == {"F001": "I01", "F002": "I02", "F003": "I03", "F004": "I04"}


def test_misses_false_flags_and_flagged_decoys_are_named():
    findings = {"judge": JUDGE, "findings": [
        finding("F001", "duplicate", "hubspot", "companies", ["co-1", "co-d1"]),  # the decoy pair, not I01
        finding("F002", "field_conflict", "both", "deals", ["dl-1"], field="stage"),  # right deal, wrong field
        finding("F003", "stale", "both", "deals", ["dl-2"]),
    ], "review": [{"object": "companies", "system": "salesforce",
                   "records": [{"seed_key": "co-2"}, {"seed_key": "co-2-dup"}], "judge": {"confidence": 0.6}}]}
    s = score(findings, KEY)
    assert s["found"] == 1
    assert s["missed"] == [{"id": "I01", "type": "duplicate", "in_review": False},
                           {"id": "I02", "type": "duplicate", "in_review": True},
                           {"id": "I03", "type": "field_conflict", "in_review": False}]
    assert s["false_flags"] == ["F001", "F002"]
    assert s["decoys_flagged"] == ["D01"]
    assert s["fuzzy"] == {"planted": 1, "found": 0} and s["review"] == 1
