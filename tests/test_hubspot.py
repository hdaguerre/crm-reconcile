import json
from datetime import date
from pathlib import Path

import pytest

from crm_reconcile.hubspot import HubSpot
from crm_reconcile.http import Http
from crm_reconcile.seed import System, generate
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


def _by_seed_key(system):
    """Pulled records in seed terms: company refs as seed keys, system ids dropped."""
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


def _expected(system):
    return {o: {r["seed_key"]: {k: (None if v == "" else v) for k, v in r.items()} for r in getattr(system, o)}
            for o in ("companies", "contacts", "deals")}


def test_pull_reads_back_only_this_batch_in_neutral_terms(hubspot):
    fake, hs = hubspot
    data = generate(seed=7, today=date(2027, 1, 4)).hubspot
    hs.ensure_schema()
    hs.load(data, batch="b1")
    hs.load(System(companies=[dict(data.companies[0], seed_key="co-old")], contacts=[], deals=[]), batch="old")

    assert _by_seed_key(hs.pull("b1")) == _expected(data)


@pytest.mark.parametrize("object_, field, value", [
    ("companies", "industry", "finance"), ("companies", "employees", 4321), ("contacts", "title", "CFO"),
    ("deals", "stage", "closed_won"), ("deals", "close_date", "2027-03-01"), ("deals", "amount", 91000)])
def test_apply_writes_a_field_fix_once_and_a_second_apply_writes_nothing(hubspot, object_, field, value):
    fake, hs = hubspot
    data = generate(seed=7, today=date(2027, 1, 4)).hubspot
    hs.ensure_schema()
    ids = hs.load(data, batch="b1")
    record_id = ids[object_][getattr(data, object_)[0]["seed_key"]]
    seen = {r["id"]: r for r in getattr(hs.pull("b1"), object_)}[record_id][field]
    fix = {"kind": "update", "system": "hubspot", "object": object_, "id": record_id, "field": field, "value": value,
           "expected": seen}
    writes = len(fake.writes)

    assert hs.apply(fix) == "written"
    assert hs.apply(fix) == "already set"
    assert len(fake.writes) == writes + 1
    assert {r["id"]: r for r in getattr(hs.pull("b1"), object_)}[record_id][field] == value


def test_apply_leaves_a_value_someone_changed_since_diagnose(hubspot):
    fake, hs = hubspot
    data = generate(seed=7, today=date(2027, 1, 4)).hubspot
    hs.ensure_schema()
    ids = hs.load(data, batch="b1")
    record_id = ids["contacts"][data.contacts[0]["seed_key"]]
    fix = {"kind": "update", "system": "hubspot", "object": "contacts", "id": record_id, "field": "title",
           "value": "CFO", "expected": "the title diagnose saw, since edited"}
    writes = len(fake.writes)

    assert hs.apply(fix) == "changed since diagnose"
    assert len(fake.writes) == writes


def test_apply_moves_a_contact_to_the_given_company_once(hubspot):
    fake, hs = hubspot
    data = generate(seed=7, today=date(2027, 1, 4)).hubspot
    hs.ensure_schema()
    ids = hs.load(data, batch="b1")
    contact = ids["contacts"][data.contacts[0]["seed_key"]]
    other = next(i for k, i in ids["companies"].items() if k != data.contacts[0]["company"])
    seen = {r["id"]: r for r in hs.pull("b1").contacts}[contact]["company"]
    fix = {"kind": "set_company", "system": "hubspot", "object": "contacts", "id": contact, "company_id": other,
           "expected": seen}

    assert hs.apply(fix) == "written"
    writes = len(fake.writes)
    assert hs.apply(fix) == "already set" and len(fake.writes) == writes
    assert {r["id"]: r for r in hs.pull("b1").contacts}[contact]["company"] == other


@pytest.mark.parametrize("kind", ["merge", "create", "review_close_date", "link"])
def test_apply_refuses_fixes_a_person_must_make(hubspot, kind):
    _, hs = hubspot
    with pytest.raises(ValueError):
        hs.apply({"kind": kind, "system": "hubspot", "object": "companies", "id": "1"})
