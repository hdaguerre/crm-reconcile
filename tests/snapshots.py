"""Turns generated test data into what `pull` returns: random system ids, company references as ids, raw website
strings in Salesforce, HubSpot ids on the linked Salesforce records, None for an empty value. Seed keys ride along
only so tests can score."""
import copy
import random
from datetime import date

from crm_reconcile.engine import Snapshot
from crm_reconcile.seed import Dataset, generate

TODAY = date(2026, 12, 30)


def snapshot(ds: Dataset, seed: int = 99) -> Snapshot:
    rng = random.Random(seed)
    new_id = lambda prefix: f"{prefix}{rng.randrange(10**9):09d}"
    out, ids = {}, {}
    for name, system in (("hubspot", ds.hubspot), ("salesforce", ds.salesforce)):
        system = copy.deepcopy(system)
        prefix = {"hubspot": "", "salesforce": "00"}[name]
        ids[name] = {o: {r["seed_key"]: new_id(prefix) for r in getattr(system, o)}
                     for o in ("companies", "contacts", "deals")}
        for o in ("companies", "contacts", "deals"):
            for r in getattr(system, o):
                r.update({k: None for k, v in r.items() if v == ""})
                r["id"] = ids[name][o][r["seed_key"]]
                if o != "companies":
                    r["company"] = ids[name]["companies"][r["company"]] if r["company"] else None
        out[name] = system
    for o in ("companies", "contacts"):
        for r in getattr(out["salesforce"], o):
            r["hubspot_id"] = ids["hubspot"][o][r["seed_key"]] if r["seed_key"] in ds.linked[o] else None
    for r in out["salesforce"].companies:
        r["domain"] = f"https://www.{r['domain']}/" if r["domain"] else None
    rng.shuffle(out["hubspot"].companies)
    rng.shuffle(out["salesforce"].contacts)
    return Snapshot(hubspot=out["hubspot"], salesforce=out["salesforce"])


def generated(seed: int = 7) -> tuple[Dataset, Snapshot]:
    ds = generate(seed=seed, today=TODAY)
    return ds, snapshot(ds)
