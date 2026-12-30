import json
from datetime import date
from pathlib import Path

import pytest

from crm_reconcile.hubspot import HubSpot
from crm_reconcile.http import Http
from crm_reconcile.seed import generate
from fake_hubspot import FakeHubSpot
from fake_server import FakeServer

MAPPING = json.loads((Path(__file__).parent.parent / "mapping.json").read_text())
STAGES = [s["hubspot"] for s in MAPPING["deal_stage"].values()]


@pytest.fixture
def hubspot():
    fake = FakeHubSpot(MAPPING["hubspot_pipeline"], STAGES)
    server = FakeServer(fake)
    yield fake, HubSpot(Http(server.url, {"Authorization": "Bearer t"}, sleep=lambda s: None), MAPPING)
    server.close()


def test_schema_adds_only_the_missing_properties_and_the_seed_key_is_unique(hubspot):
    fake, hs = hubspot
    fake.properties["companies"].add("crm_reconcile_batch")
    assert len(hs.ensure_schema()) == 5
    assert hs.ensure_schema() == []
    assert all({"crm_reconcile_batch", "crm_reconcile_seed_key"} <= p for p in fake.properties.values())


def test_loading_twice_creates_each_record_once_tagged_mapped_and_associated(hubspot):
    fake, hs = hubspot
    data = generate(seed=7, today=date(2027, 1, 4)).hubspot
    hs.ensure_schema()
    ids = hs.load(data, batch="b1")
    assert {o: len(ids[o]) for o in ids} == {"companies": len(data.companies), "contacts": len(data.contacts),
                                             "deals": len(data.deals)}
    created, associations = fake.created, set(fake.associations)
    assert hs.load(data, batch="b1") == ids
    assert fake.created == created == len(data.companies) + len(data.contacts) + len(data.deals)
    assert fake.associations == associations

    stored = fake.records
    assert all(r["properties"]["crm_reconcile_batch"] == "b1" for o in stored.values() for r in o.values())
    deal = data.deals[0]
    stage_id = next(s["id"] for s in fake.pipeline["stages"]
                    if s["label"] == MAPPING["deal_stage"][deal["stage"]]["hubspot"])
    assert stored["deals"][deal["seed_key"]]["properties"]["dealstage"] == stage_id
    company = data.companies[0]
    assert stored["companies"][company["seed_key"]]["properties"]["industry"] == \
        MAPPING["industry"][company["industry"]]["hubspot"]

    linked_contacts = {(f, t) for (fo, f, to, t) in fake.associations if fo == "contacts"}
    expected = {(ids["contacts"][c["seed_key"]], ids["companies"][c["company"]]) for c in data.contacts if c["company"]}
    assert linked_contacts == expected
    expected_deals = {(ids["deals"][d["seed_key"]], ids["companies"][d["company"]]) for d in data.deals}
    assert {(f, t) for (fo, f, to, t) in fake.associations if fo == "deals"} == expected_deals


def test_a_stage_label_missing_from_the_portal_fails_before_writing_anything(hubspot):
    fake, hs = hubspot
    fake.pipeline["stages"] = fake.pipeline["stages"][1:]
    hs.ensure_schema()
    with pytest.raises(ValueError, match="Initial outreach"):
        hs.load(generate(seed=7, today=date(2027, 1, 4)).hubspot, batch="b1")
    assert fake.created == 0


def test_a_reload_removes_company_links_the_data_no_longer_has(hubspot):
    import copy
    fake, hs = hubspot
    data = generate(seed=7, today=date(2027, 1, 4)).hubspot
    hs.ensure_schema()
    hs.load(data, batch="b1")
    changed = copy.deepcopy(data)
    contact = next(c for c in changed.contacts if c["company"])
    deal = changed.deals[0]
    contact["company"] = None
    deal["company"] = next(c["seed_key"] for c in changed.companies if c["seed_key"] != deal["company"])
    ids = hs.load(changed, batch="b1")
    contact_links = {t for (fo, f, to, t) in fake.associations if fo == "contacts" and f == ids["contacts"][contact["seed_key"]]}
    deal_links = {t for (fo, f, to, t) in fake.associations if fo == "deals" and f == ids["deals"][deal["seed_key"]]}
    assert contact_links == set()
    assert deal_links == {ids["companies"][deal["company"]]}
