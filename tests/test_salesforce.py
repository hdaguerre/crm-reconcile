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
