from datetime import date

from crm_reconcile.seed import generate

TODAY = date(2027, 1, 4)


def test_same_seed_gives_identical_data_and_another_seed_does_not():
    assert generate(seed=7, today=TODAY) == generate(seed=7, today=TODAY)
    assert generate(seed=7, today=TODAY) != generate(seed=8, today=TODAY)


def test_each_system_holds_the_spec_volumes():
    ds = generate(seed=7, today=TODAY)
    for system in (ds.hubspot, ds.salesforce):
        assert 195 <= len(system.companies) <= 215
        assert 590 <= len(system.contacts) <= 615
        assert 145 <= len(system.deals) <= 160


def _by_key(records):
    return {r["seed_key"]: r for r in records}


def _issues(ds, type_):
    return [i for i in ds.answer_key if i["type"] == type_]


def test_ten_planted_duplicates_five_per_system_four_fuzzy_and_each_is_real():
    ds = generate(seed=7, today=TODAY)
    dups = _issues(ds, "duplicate")
    assert len(dups) == 10
    assert sorted(i["system"] for i in dups) == ["hubspot"] * 5 + ["salesforce"] * 5
    assert sum(i["fuzzy"] for i in dups) == 4
    for i in dups:
        records = _by_key(getattr(getattr(ds, i["system"]), i["object"]))
        original, copy_ = (records[k] for k in i["seed_keys"])
        if i["object"] == "contacts" and i["system"] == "hubspot":
            # HubSpot refuses a second contact with the same email, so its duplicates are the same person on an alias
            assert (original["first_name"], original["last_name"], original["company"]) == (
                copy_["first_name"], copy_["last_name"], copy_["company"])
            assert original["email"].lower() != copy_["email"].lower()
        elif i["object"] == "contacts":
            assert original["email"].lower() == copy_["email"].lower()
        elif i["fuzzy"]:
            assert not copy_["domain"]
            assert copy_["name"] != original["name"]
            assert copy_["name"].split()[0] == original["name"].split()[0]
        else:
            assert original["domain"] == copy_["domain"]
            assert copy_["name"] != original["name"]


OTHER = {"hubspot": "salesforce", "salesforce": "hubspot"}


def test_eight_records_exist_in_one_system_only_four_each_way():
    ds = generate(seed=7, today=TODAY)
    only = _issues(ds, "one_system_only")
    assert sorted(i["system"] for i in only) == ["hubspot"] * 4 + ["salesforce"] * 4
    for i in only:
        [key] = i["seed_keys"]
        assert key in _by_key(getattr(getattr(ds, i["system"]), i["object"]))
        assert key not in _by_key(getattr(getattr(ds, OTHER[i["system"]]), i["object"]))


def test_ten_field_conflicts_each_differs_on_exactly_that_field():
    ds = generate(seed=7, today=TODAY)
    conflicts = _issues(ds, "field_conflict")
    assert sorted((i["object"], i["field"]) for i in conflicts) == sorted([
        ("deals", "amount"), ("deals", "amount"), ("deals", "stage"), ("deals", "stage"),
        ("deals", "close_date"), ("deals", "close_date"), ("companies", "phone"), ("companies", "industry"),
        ("contacts", "title"), ("contacts", "phone")])
    for i in conflicts:
        [key] = i["seed_keys"]
        hs = _by_key(getattr(ds.hubspot, i["object"]))[key]
        sf = _by_key(getattr(ds.salesforce, i["object"]))[key]
        assert [f for f in hs if hs[f] != sf[f]] == [i["field"]]


def test_six_contacts_lost_their_company_in_one_system_only():
    ds = generate(seed=7, today=TODAY)
    orphans = _issues(ds, "orphan_contact")
    assert sorted(i["system"] for i in orphans) == ["hubspot"] * 3 + ["salesforce"] * 3
    for i in orphans:
        [key] = i["seed_keys"]
        assert _by_key(getattr(ds, i["system"]).contacts)[key]["company"] is None
        assert _by_key(getattr(ds, OTHER[i["system"]]).contacts)[key]["company"]


def test_six_open_deals_have_a_close_date_in_the_past_in_both_systems():
    ds = generate(seed=7, today=TODAY)
    stale = _issues(ds, "stale")
    assert len(stale) == 6
    for i in stale:
        [key] = i["seed_keys"]
        for system in (ds.hubspot, ds.salesforce):
            deal = _by_key(system.deals)[key]
            assert deal["stage"] in ("prospecting", "qualification", "proposal", "negotiation")
            assert deal["close_date"] < TODAY.isoformat()


def test_forty_issues_with_unique_ids_split_as_decided():
    ds = generate(seed=7, today=TODAY)
    assert len({i["id"] for i in ds.answer_key}) == len(ds.answer_key) == 40
    counts = {}
    for i in ds.answer_key:
        counts[i["type"]] = counts.get(i["type"], 0) + 1
    assert counts == {"duplicate": 10, "one_system_only": 8, "field_conflict": 10, "orphan_contact": 6, "stale": 6}


def test_eight_decoys_look_like_issues_but_are_not_in_the_answer_key():
    ds = generate(seed=7, today=TODAY)
    assert sorted(d["kind"] for d in ds.decoys) == sorted(
        ["similar_company_name"] * 3 + ["same_contact_name"] * 2 + ["phone_format"] * 2 + ["email_case"])
    planted = {k for i in ds.answer_key for k in i["seed_keys"]}
    for d in ds.decoys:
        assert not planted & set(d["seed_keys"])
        hs, sf = (_by_key(getattr(s, d["object"])) for s in (ds.hubspot, ds.salesforce))
        if d["kind"] == "similar_company_name":
            a, b = (hs[k] for k in d["seed_keys"])
            assert a["name"].split()[0] == b["name"].split()[0] and a["domain"] != b["domain"]
            assert all(k in sf for k in d["seed_keys"])
        elif d["kind"] == "same_contact_name":
            a, b = (hs[k] for k in d["seed_keys"])
            assert (a["first_name"], a["last_name"]) == (b["first_name"], b["last_name"])
            assert a["email"] != b["email"] and a["company"] != b["company"]
        elif d["kind"] == "phone_format":
            [k] = d["seed_keys"]
            assert hs[k]["phone"] != sf[k]["phone"]
            assert [c for c in hs[k]["phone"] if c.isdigit()][-10:] == [c for c in sf[k]["phone"] if c.isdigit()][-10:]
        else:
            [k] = d["seed_keys"]
            assert hs[k]["email"] == hs[k]["email"].lower(), "HubSpot stores emails lowercased"
            assert sf[k]["email"] != hs[k]["email"] and sf[k]["email"].lower() == hs[k]["email"]


def test_every_other_record_is_identical_in_both_systems():
    ds = generate(seed=7, today=TODAY)
    marked = {k for x in ds.answer_key + ds.decoys for k in x["seed_keys"]}
    for object_ in ("companies", "contacts", "deals"):
        hs, sf = (_by_key(getattr(s, object_)) for s in (ds.hubspot, ds.salesforce))
        for key in (hs.keys() & sf.keys()) - marked:
            assert hs[key] == sf[key], key


def test_hubspot_emails_are_unique_and_lowercase_for_every_seed():
    for seed in range(30):
        emails = [c["email"] for c in generate(seed=seed, today=TODAY).hubspot.contacts]
        assert all(e == e.lower() for e in emails)
        assert len(set(emails)) == len(emails), seed


def test_seed_keys_are_unique_within_each_object():
    ds = generate(seed=7, today=TODAY)
    for system in (ds.hubspot, ds.salesforce):
        for records in (system.companies, system.contacts, system.deals):
            keys = [r["seed_key"] for r in records]
            assert len(set(keys)) == len(keys)


def test_most_paired_companies_and_contacts_are_linked_and_only_pairs_are():
    ds = generate(seed=7, today=TODAY)
    for object_ in ("companies", "contacts"):
        both = _by_key(getattr(ds.hubspot, object_)).keys() & _by_key(getattr(ds.salesforce, object_)).keys()
        linked = ds.linked[object_]
        assert linked <= both
        assert 0.75 <= len(linked) / len(both) <= 0.85


def test_mapping_covers_every_stage_and_industry_the_generator_uses():
    import json
    from pathlib import Path
    from crm_reconcile.seed import CLOSED_STAGES, INDUSTRIES, OPEN_STAGES
    mapping = json.loads((Path(__file__).parent.parent / "mapping.json").read_text())
    assert set(mapping["deal_stage"]) == set(OPEN_STAGES + CLOSED_STAGES)
    assert set(mapping["industry"]) == set(INDUSTRIES.values())


def _base(records):
    return [r for r in records if "-" in r["seed_key"] and r["seed_key"].split("-")[1].isdigit()
            and not r["seed_key"].endswith("-dup")]


def test_different_base_companies_do_not_look_alike_to_a_fuzzy_matcher():
    from difflib import SequenceMatcher
    brands = [c["name"].rsplit(" ", 1)[0].lower() for c in _base(generate(seed=7, today=TODAY).hubspot.companies)]
    ratio = lambda a, b: max(SequenceMatcher(None, a, b).ratio(), SequenceMatcher(None, b, a).ratio())
    alike = [(a, b) for i, a in enumerate(brands) for b in brands[i + 1:] if ratio(a, b) >= 0.75]
    assert alike == []


def test_every_phone_number_is_unique_across_companies_and_contacts():
    ds = generate(seed=7, today=TODAY)
    phones = [r["phone"] for r in ds.hubspot.companies + ds.hubspot.contacts if not r["seed_key"].endswith("-dup")
              or r in ds.hubspot.companies]  # a duplicate contact is the same person: it keeps their phone
    assert len(set(phones)) == len(phones)


def test_few_base_contacts_share_a_full_name():
    from collections import Counter
    names = Counter((c["first_name"], c["last_name"]) for c in _base(generate(seed=7, today=TODAY).hubspot.contacts))
    assert sum(n for n in names.values() if n > 1) <= 30
