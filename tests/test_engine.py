import json
from pathlib import Path

from crm_reconcile.engine import Snapshot, diagnose
from crm_reconcile.seed import System
from snapshots import TODAY, generated

OWNERSHIP = json.loads((Path(__file__).parent.parent / "ownership.json").read_text())


class FakeJudge:
    """Says two companies are the same when one name starts with the other's brand. Counts its calls."""

    def __init__(self, confidence: float = 0.95):
        self.calls, self.confidence = [], confidence

    def __call__(self, a: dict, b: dict) -> dict:
        self.calls.append((a["name"], b["name"]))
        same = a["name"].split()[0] == b["name"].split()[0]
        return {"same": same, "confidence": self.confidence, "reason": "fake"}


def _keys(finding):
    return sorted(r["seed_key"] for r in finding["records"])


def _found(diagnosis, type_):
    return [f for f in diagnosis.findings if f["type"] == type_]


def _planted(ds, type_):
    return [i for i in ds.answer_key if i["type"] == type_]


def test_exact_duplicates_are_found_by_domain_email_or_same_person_at_same_company():
    ds, snap = generated()
    d = diagnose(snap, FakeJudge(), OWNERSHIP, TODAY)
    exact = sorted(sorted(i["seed_keys"]) for i in _planted(ds, "duplicate") if not i["fuzzy"])
    found = sorted(_keys(f) for f in _found(d, "duplicate") if not f.get("fuzzy"))
    assert found == exact
    for f in _found(d, "duplicate"):
        assert f["fix"]["kind"] == "merge"


def test_fuzzy_duplicates_go_to_the_judge_and_only_pairs_missing_a_domain_do():
    ds, snap = generated()
    judge = FakeJudge()
    d = diagnose(snap, judge, OWNERSHIP, TODAY)
    fuzzy = sorted(sorted(i["seed_keys"]) for i in _planted(ds, "duplicate") if i["fuzzy"])
    assert sorted(_keys(f) for f in _found(d, "duplicate") if f.get("fuzzy")) == fuzzy
    assert d.judge_calls == len(judge.calls) <= 8
    assert all(f["confidence"] >= 0.8 for f in _found(d, "duplicate") if f.get("fuzzy"))


def test_a_judge_below_the_confidence_bar_sends_the_pair_to_review_not_to_findings():
    ds, snap = generated()
    d = diagnose(snap, FakeJudge(confidence=0.6), OWNERSHIP, TODAY)
    assert not [f for f in _found(d, "duplicate") if f.get("fuzzy")]
    assert sorted(sorted(r["seed_key"] for r in x["records"]) for x in d.review) == sorted(
        sorted(i["seed_keys"]) for i in _planted(ds, "duplicate") if i["fuzzy"])


def test_records_in_one_system_only_are_found_and_duplicate_copies_are_not_counted_again():
    ds, snap = generated()
    d = diagnose(snap, FakeJudge(), OWNERSHIP, TODAY)
    planted = sorted((i["system"], i["seed_keys"][0]) for i in _planted(ds, "one_system_only"))
    assert sorted((f["system"], f["records"][0]["seed_key"]) for f in _found(d, "one_system_only")) == planted
    assert all(f["fix"]["kind"] == "create" for f in _found(d, "one_system_only"))


def test_pairs_matched_by_domain_or_email_but_not_linked_get_a_link_fix_with_the_hubspot_id():
    ds, snap = generated()
    d = diagnose(snap, FakeJudge(), OWNERSHIP, TODAY)
    hs_ids = {o: {r["seed_key"]: r["id"] for r in getattr(snap.hubspot, o)} for o in ("companies", "contacts")}
    sf = {o: {r["seed_key"]: r for r in getattr(snap.salesforce, o)} for o in ("companies", "contacts")}
    expected = sorted((o, k) for o in ("companies", "contacts") for k in hs_ids[o].keys() & sf[o].keys()
                      if sf[o][k]["hubspot_id"] is None)
    links = _found(d, "unlinked")
    assert sorted((f["object"], f["records"][0]["seed_key"]) for f in links) == expected
    for f in links:
        key = f["records"][0]["seed_key"]
        assert f["fix"] == {"kind": "link", "system": "salesforce", "object": f["object"],
                            "id": sf[f["object"]][key]["id"], "hubspot_id": hs_ids[f["object"]][key], "expected": None}


def test_field_conflicts_are_found_exactly_and_the_fix_copies_the_owners_value():
    ds, snap = generated()
    d = diagnose(snap, FakeJudge(), OWNERSHIP, TODAY)
    conflicts = _found(d, "field_conflict")
    assert sorted((f["object"], f["field"], f["records"][0]["seed_key"]) for f in conflicts) == sorted(
        (i["object"], i["field"], i["seed_keys"][0]) for i in _planted(ds, "field_conflict"))
    for f in conflicts:
        owner = OWNERSHIP[f["object"]][f["field"]]["owner"]
        other = "salesforce" if owner == "hubspot" else "hubspot"
        target = next(r for r in f["records"] if r["system"] == other)
        assert f["fix"] == {"kind": "update", "system": other, "object": f["object"], "id": target["id"],
                            "field": f["field"], "value": f["values"][owner], "expected": f["values"][other]}


def test_contacts_without_a_company_get_linked_to_the_company_the_other_system_has():
    ds, snap = generated()
    d = diagnose(snap, FakeJudge(), OWNERSHIP, TODAY)
    orphans = _found(d, "orphan_contact")
    assert sorted((f["system"], f["records"][0]["seed_key"]) for f in orphans) == sorted(
        (i["system"], i["seed_keys"][0]) for i in _planted(ds, "orphan_contact"))
    for f in orphans:
        key = f["records"][0]["seed_key"]
        other = "salesforce" if f["system"] == "hubspot" else "hubspot"
        company_key = next(c for c in getattr(ds, other).contacts if c["seed_key"] == key)["company"]
        company_id = next(c["id"] for c in getattr(snap, f["system"]).companies if c["seed_key"] == company_key)
        assert f["fix"] == {"kind": "set_company", "system": f["system"], "object": "contacts",
                            "id": f["records"][0]["id"], "company_id": company_id, "expected": None}


def test_open_deals_past_their_close_date_are_flagged_for_their_owner_not_auto_fixed():
    ds, snap = generated()
    d = diagnose(snap, FakeJudge(), OWNERSHIP, TODAY)
    stale = _found(d, "stale")
    assert sorted(f["records"][0]["seed_key"] for f in stale) == sorted(i["seed_keys"][0] for i in _planted(ds, "stale"))
    assert all(f["fix"]["kind"] == "review_close_date" for f in stale)


ISSUE_TYPES = {"duplicate", "one_system_only", "field_conflict", "orphan_contact", "stale"}


def test_on_generated_data_the_findings_match_the_answer_key_exactly_and_no_decoy_is_flagged():
    for seed in (7, 11, 23):
        ds, snap = generated(seed)
        d = diagnose(snap, FakeJudge(), OWNERSHIP, TODAY)
        found = sorted((f["type"], tuple(sorted({r["seed_key"] for r in f["records"]})))
                       for f in d.findings if f["type"] in ISSUE_TYPES)
        planted = sorted((i["type"], tuple(sorted(i["seed_keys"]))) for i in ds.answer_key)
        assert found == planted, seed
        decoy_keys = {k for x in ds.decoys for k in x["seed_keys"]}
        assert not [f for f in d.findings if f["type"] in ISSUE_TYPES
                    and decoy_keys & {r["seed_key"] for r in f["records"]}], seed


def test_every_record_a_finding_names_carries_a_readable_label():
    ds, snap = generated()
    d = diagnose(snap, FakeJudge(), OWNERSHIP, TODAY)
    by_id = {r["id"]: r for s in ("hubspot", "salesforce") for o in ("companies", "contacts", "deals")
             for r in getattr(getattr(snap, s), o)}
    for f in d.findings:
        for ref in f["records"]:
            r = by_id[ref["id"]]
            expected = r.get("name") or f"{r['first_name']} {r['last_name']}"
            assert ref["label"] == expected
            assert ref["detail"] == {"companies": r.get("domain"), "contacts": r.get("email"),
                                     "deals": f"{r.get('stage')}, closes {r.get('close_date')}"}[f["object"]]


def test_blank_names_and_dates_dont_break_the_diagnosis_or_pair_strangers():
    company = {"domain": None, "phone": None, "city": None, "industry": None, "employees": None}
    contact = {"first_name": None, "last_name": None, "title": None, "phone": None, "company": "1"}
    side = lambda: System(
        companies=[{"id": "1", "name": None, **company}, {"id": "2", "name": None, **company}],
        contacts=[{"id": "3", "email": "a@x.example", **contact}, {"id": "4", "email": "b@x.example", **contact}],
        deals=[{"id": "5", "name": None, "amount": None, "stage": "proposal", "close_date": None, "company": "1"}])
    judge = FakeJudge()
    d = diagnose(Snapshot(hubspot=side(), salesforce=side()), judge, OWNERSHIP, TODAY)
    assert judge.calls == [] and not _found(d, "duplicate") and not _found(d, "stale")
    assert {r["label"] for f in d.findings if f["object"] == "contacts" for r in f["records"]} == {"(no name)"}
