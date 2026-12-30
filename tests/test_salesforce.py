import json
from datetime import date
from pathlib import Path

import pytest

from crm_reconcile.http import Http
from crm_reconcile.salesforce import Salesforce
from crm_reconcile.seed import generate
from fake_salesforce import FakeSalesforce
from fake_server import FakeServer

MAPPING = json.loads((Path(__file__).parent.parent / "mapping.json").read_text())
DS = generate(seed=7, today=date(2027, 1, 4))
HS_IDS = {o: {r["seed_key"]: f"hs-{r['seed_key']}" for r in getattr(DS.hubspot, o)}
          for o in ("companies", "contacts", "deals")}


@pytest.fixture
def salesforce():
    fake = FakeSalesforce()
    server = FakeServer(fake)
    yield fake, server, Salesforce(Http(server.url, {"Authorization": "Bearer t"}, sleep=lambda s: None), MAPPING)
    server.close()


def test_loading_twice_creates_each_record_once(salesforce):
    fake, _, sf = salesforce
    data = DS.salesforce
    ids = sf.load(data, batch="b1", hubspot_ids=HS_IDS, linked=DS.linked)
    total = len(data.companies) + len(data.contacts) + len(data.deals)
    assert fake.created == total
    assert sf.load(data, batch="b1", hubspot_ids=HS_IDS, linked=DS.linked) == ids
    assert fake.created == total


def test_records_are_tagged_mapped_linked_and_attached_to_their_account(salesforce):
    fake, server, sf = salesforce
    data = DS.salesforce
    sf.load(data, batch="b1", hubspot_ids=HS_IDS, linked=DS.linked)
    accounts, contacts, opps = (fake.records[t] for t in ("Account", "Contact", "Opportunity"))
    assert all(r["CRM_Reconcile_Batch__c"] == "b1" for t in fake.records.values() for r in t.values())
    assert all(r["headers"].get("Sforce-Duplicate-Rule-Header") == "allowSave=true" for r in server.requests)

    for c in data.companies:
        a = accounts[c["seed_key"]]
        assert a.get("HubSpot_Id__c") == (HS_IDS["companies"][c["seed_key"]]
                                          if c["seed_key"] in DS.linked["companies"] else None)
        assert a["Industry"] == MAPPING["industry"][c["industry"]]["salesforce"]
        assert a["Website"] == (f"https://www.{c['domain']}" if c["domain"] else None)
    for c in data.contacts:
        expected = accounts[c["company"]]["Id"] if c["company"] else None
        assert contacts[c["seed_key"]].get("AccountId") == expected
        assert contacts[c["seed_key"]].get("HubSpot_Id__c") == (
            HS_IDS["contacts"][c["seed_key"]] if c["seed_key"] in DS.linked["contacts"] else None)
    for d in data.deals:
        o = opps[d["seed_key"]]
        assert (o["AccountId"], o["StageName"], o["CloseDate"], o["Amount"]) == (
            accounts[d["company"]]["Id"], MAPPING["deal_stage"][d["stage"]]["salesforce"], d["close_date"], d["amount"])


def test_a_rejected_record_stops_the_load_and_names_the_record_and_reason(salesforce):
    fake, _, sf = salesforce
    fake.reject.add(DS.salesforce.contacts[5]["seed_key"])
    with pytest.raises(RuntimeError, match=rf"{DS.salesforce.contacts[5]['seed_key']}.*rejected by fake"):
        sf.load(DS.salesforce, batch="b1", hubspot_ids=HS_IDS, linked=DS.linked)


def test_a_reload_detaches_a_contact_whose_company_is_gone(salesforce):
    import copy
    fake, _, sf = salesforce
    sf.load(DS.salesforce, batch="b1", hubspot_ids=HS_IDS, linked=DS.linked)
    changed = copy.deepcopy(DS.salesforce)
    contact = next(c for c in changed.contacts if c["company"])
    contact["company"] = None
    sf.load(changed, batch="b1", hubspot_ids=HS_IDS, linked=DS.linked)
    assert fake.records["Contact"][contact["seed_key"]].get("AccountId") is None


def test_a_reload_clears_the_hubspot_id_of_records_no_longer_linked(salesforce):
    fake, _, sf = salesforce
    sf.load(DS.salesforce, batch="b1", hubspot_ids=HS_IDS, linked=DS.linked)
    key = sorted(DS.linked["companies"])[0]
    fewer = {o: keys - {key} for o, keys in DS.linked.items()}
    sf.load(DS.salesforce, batch="b1", hubspot_ids=HS_IDS, linked=fewer)
    assert fake.records["Account"][key].get("HubSpot_Id__c") is None


def _by_seed_key(system):
    names = {r["id"]: r["seed_key"] for r in system.companies}
    out = {}
    for o in ("companies", "contacts", "deals"):
        out[o] = {}
        for r in getattr(system, o):
            r = {k: v for k, v in r.items() if k != "id"}
            if o != "companies":
                r["company"] = names.get(r["company"]) if r["company"] else None
            out[o][r["seed_key"]] = r
    return out


def _expected(system, linked):
    out = {o: {} for o in ("companies", "contacts", "deals")}
    for o in out:
        for r in getattr(system, o):
            r = {k: (None if v == "" else v) for k, v in r.items() if k != "lifecycle"}  # HubSpot-only field
            if o == "companies":
                r["domain"] = f"https://www.{r['domain']}" if r["domain"] else None  # the raw Website
            if o != "deals":
                r["hubspot_id"] = HS_IDS[o][r["seed_key"]] if r["seed_key"] in linked[o] else None
            out[o][r["seed_key"]] = r
    return out


def test_pull_reads_back_only_this_batch_in_neutral_terms(salesforce):
    fake, _, sf = salesforce
    sf.load(DS.salesforce, batch="b1", hubspot_ids=HS_IDS, linked=DS.linked)
    fake.records["Account"]["co-old"] = {"Id": "001OLD", "CRM_Reconcile_Batch__c": "old", "Name": "Old Co"}

    assert _by_seed_key(sf.pull("b1")) == _expected(DS.salesforce, DS.linked)


def test_pull_refuses_a_batch_name_that_could_change_the_query(salesforce):
    _, _, sf = salesforce
    with pytest.raises(ValueError):
        sf.pull("b1' OR Name != '")


@pytest.mark.parametrize("object_, field, value", [
    ("companies", "phone", "+1 212 555 0199"), ("companies", "industry", "finance"), ("contacts", "title", "CFO"),
    ("deals", "stage", "closed_won"), ("deals", "amount", 91000)])
def test_apply_writes_a_field_fix_once_and_a_second_apply_writes_nothing(salesforce, object_, field, value):
    fake, _, sf = salesforce
    ids = sf.load(DS.salesforce, batch="b1", hubspot_ids=HS_IDS, linked=DS.linked)
    record_id = ids[object_][getattr(DS.salesforce, object_)[0]["seed_key"]]
    seen = {r["id"]: r for r in getattr(sf.pull("b1"), object_)}[record_id][field]
    fix = {"kind": "update", "system": "salesforce", "object": object_, "id": record_id, "field": field,
           "value": value, "expected": seen}
    writes = len(fake.writes)

    assert sf.apply(fix) == "written"
    assert sf.apply(fix) == "already set"
    assert len(fake.writes) == writes + 1
    assert {r["id"]: r for r in getattr(sf.pull("b1"), object_)}[record_id][field] == value


@pytest.mark.parametrize("fix", [
    {"kind": "link", "system": "salesforce", "object": "contacts", "hubspot_id": "hs-new"},
    {"kind": "set_company", "system": "salesforce", "object": "contacts", "company_id": "OTHER"}])
def test_apply_links_and_moves_a_contact_once(salesforce, fix):
    fake, _, sf = salesforce
    ids = sf.load(DS.salesforce, batch="b1", hubspot_ids=HS_IDS, linked=DS.linked)
    contact = DS.salesforce.contacts[0]
    fix = dict(fix, id=ids["contacts"][contact["seed_key"]])
    if fix["kind"] == "set_company":
        fix["company_id"] = next(i for k, i in ids["companies"].items() if k != contact["company"])
    seen = {r["id"]: r for r in sf.pull("b1").contacts}[fix["id"]]
    fix["expected"] = seen["hubspot_id" if fix["kind"] == "link" else "company"]
    writes = len(fake.writes)

    assert sf.apply(fix) == "written"
    assert sf.apply(fix) == "already set"
    assert len(fake.writes) == writes + 1
    pulled = {r["id"]: r for r in sf.pull("b1").contacts}[fix["id"]]
    assert pulled["hubspot_id" if fix["kind"] == "link" else "company"] == fix.get("hubspot_id", fix.get("company_id"))


@pytest.mark.parametrize("kind", ["merge", "create", "review_close_date"])
def test_apply_refuses_fixes_a_person_must_make(salesforce, kind):
    _, _, sf = salesforce
    with pytest.raises(ValueError):
        sf.apply({"kind": kind, "system": "salesforce", "object": "companies", "id": "1"})


def test_apply_leaves_a_changed_value_and_never_overrides_the_duplicate_rules(salesforce):
    fake, server, sf = salesforce
    ids = sf.load(DS.salesforce, batch="b1", hubspot_ids=HS_IDS, linked=DS.linked)
    account = ids["companies"][DS.salesforce.companies[0]["seed_key"]]
    fix = {"kind": "update", "system": "salesforce", "object": "companies", "id": account, "field": "phone",
           "value": "+1 212 555 0199", "expected": "+1 999 555 0000"}
    writes = len(fake.writes)
    assert sf.apply(fix) == "changed since diagnose" and len(fake.writes) == writes

    sf.apply(dict(fix, expected=DS.salesforce.companies[0]["phone"]))
    patch = next(r for r in server.requests if r["method"] == "PATCH" and "/data/v62.0/sobjects/Account/" in r["path"])
    assert "Sforce-Duplicate-Rule-Header" not in patch["headers"]
