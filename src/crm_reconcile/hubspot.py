"""The only module that writes test data to HubSpot: schema, batch upserts by seed key, associations.

Reruns are safe: every record is upserted by its unique seed key, and default associations are idempotent.
"""
from .http import Http
from .seed import System

API = "https://api.hubapi.com"
BATCH, SEED = "crm_reconcile_batch", "crm_reconcile_seed_key"
OBJECTS = ("companies", "contacts", "deals")
GROUPS = {"companies": "companyinformation", "contacts": "contactinformation", "deals": "dealinformation"}
CHUNK = 100  # HubSpot batch limit


def _chunks(items: list, size: int = CHUNK):
    for i in range(0, len(items), size):
        yield items[i:i + size]


class HubSpot:
    def __init__(self, http: Http, mapping: dict):
        self.http, self.mapping = http, mapping

    def ensure_schema(self) -> list[str]:
        """Creates the batch and seed key properties where missing. Returns '<object>.<property>' for each new one."""
        created = []
        for object_ in OBJECTS:
            have = {p["name"] for p in self.http.request("GET", f"/crm/v3/properties/{object_}")["results"]}
            for name, label, unique in [(BATCH, "CRM Reconcile batch", False), (SEED, "CRM Reconcile seed key", True)]:
                if name not in have:
                    self.http.request("POST", f"/crm/v3/properties/{object_}", json={
                        "name": name, "label": label, "type": "string", "fieldType": "text",
                        "groupName": GROUPS[object_], "hasUniqueValue": unique})
                    created.append(f"{object_}.{name}")
        return created

    def _stage_ids(self) -> tuple[str, dict[str, str]]:
        """Pipeline id and neutral stage -> HubSpot stage id, looked up by the labels in mapping.json."""
        label = self.mapping["hubspot_pipeline"]
        pipelines = self.http.request("GET", "/crm/v3/pipelines/deals")["results"]
        pipeline = next((p for p in pipelines if p["label"] == label), None)
        if not pipeline:
            raise ValueError(f"no deal pipeline labelled {label!r} in this portal")
        by_label = {s["label"]: s["id"] for s in pipeline["stages"]}
        missing = [m["hubspot"] for m in self.mapping["deal_stage"].values() if m["hubspot"] not in by_label]
        if missing:
            raise ValueError(f"deal stages not in pipeline {label!r}: {missing}")
        return pipeline["id"], {k: by_label[m["hubspot"]] for k, m in self.mapping["deal_stage"].items()}

    def _properties(self, object_: str, r: dict, batch: str, pipeline: str, stages: dict) -> dict:
        if object_ == "companies":
            p = {"name": r["name"], "domain": r["domain"], "phone": r["phone"], "city": r["city"],
                 "industry": self.mapping["industry"][r["industry"]]["hubspot"],
                 "numberofemployees": r["employees"]}
        elif object_ == "contacts":
            p = {"firstname": r["first_name"], "lastname": r["last_name"], "email": r["email"],
                 "jobtitle": r["title"], "phone": r["phone"], "lifecyclestage": r["lifecycle"]}
        else:
            p = {"dealname": r["name"], "amount": r["amount"], "pipeline": pipeline,
                 "dealstage": stages[r["stage"]], "closedate": f"{r['close_date']}T12:00:00Z"}
        return p | {BATCH: batch}

    def load(self, system: System, batch: str) -> dict[str, dict[str, str]]:
        """Upserts every record, then links contacts and deals to their companies. Returns HubSpot ids by seed key."""
        pipeline, stages = self._stage_ids()
        ids = {}
        for object_ in OBJECTS:
            records = getattr(system, object_)
            for chunk in _chunks(records):
                self.http.request("POST", f"/crm/v3/objects/{object_}/batch/upsert", json={"inputs": [
                    {"idProperty": SEED, "id": r["seed_key"],
                     "properties": self._properties(object_, r, batch, pipeline, stages)} for r in chunk]})
            ids[object_] = self._ids(object_, [r["seed_key"] for r in records])
        for object_ in ("contacts", "deals"):
            want = {ids[object_][r["seed_key"]]: ids["companies"][r["company"]] if r["company"] else None
                    for r in getattr(system, object_)}
            self._converge_links(object_, want)
        return ids

    def _converge_links(self, object_: str, want: dict[str, str | None]) -> None:
        """Makes each record's company links exactly `want`: adds the missing link, archives any other."""
        have: dict[str, set[str]] = {}
        for chunk in _chunks(list(want)):
            found = self.http.request("POST", f"/crm/v4/associations/{object_}/companies/batch/read",
                                      json={"inputs": [{"id": i} for i in chunk]})["results"]
            have.update({r["from"]["id"]: {str(t["toObjectId"]) for t in r["to"]} for r in found})
        extra = [{"from": {"id": f}, "to": [{"id": t} for t in sorted(have.get(f, set()) - {want[f]})]}
                 for f in want if have.get(f, set()) - {want[f]}]
        missing = [{"from": {"id": f}, "to": {"id": t}} for f, t in want.items() if t and t not in have.get(f, set())]
        for chunk in _chunks(extra):
            self.http.request("POST", f"/crm/v4/associations/{object_}/companies/batch/archive", json={"inputs": chunk})
        for chunk in _chunks(missing):
            self.http.request("POST", f"/crm/v4/associations/{object_}/companies/batch/associate/default",
                              json={"inputs": chunk})

    def _ids(self, object_: str, keys: list[str]) -> dict[str, str]:
        out = {}
        for chunk in _chunks(keys):
            found = self.http.request("POST", f"/crm/v3/objects/{object_}/batch/read", json={
                "idProperty": SEED, "inputs": [{"id": k} for k in chunk], "properties": [SEED]})["results"]
            out.update({r["properties"][SEED]: r["id"] for r in found})
        missing = set(keys) - out.keys()
        if missing:
            raise RuntimeError(f"HubSpot {object_}: {len(missing)} records not found after upsert")
        return out
