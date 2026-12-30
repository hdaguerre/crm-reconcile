"""The only module that talks to HubSpot: schema, batch upserts by seed key, associations, pull and apply.

Reruns are safe: every record is upserted by its unique seed key, and default associations are idempotent.
Pull reads only records tagged with the given batch. Apply reads the current value first and writes only a change.
"""
from .http import Http
from .seed import System

API = "https://api.hubapi.com"
BATCH, SEED = "crm_reconcile_batch", "crm_reconcile_seed_key"
OBJECTS = ("companies", "contacts", "deals")
GROUPS = {"companies": "companyinformation", "contacts": "contactinformation", "deals": "dealinformation"}
CHUNK = 100  # HubSpot batch limit
SEARCH_PAGE, SEARCH_CAP = 200, 10_000  # search returns at most 200 per page and pages no further than 10,000
PROPS = {  # neutral field -> HubSpot property
    "companies": {"name": "name", "domain": "domain", "phone": "phone", "city": "city", "industry": "industry",
                  "employees": "numberofemployees"},
    "contacts": {"first_name": "firstname", "last_name": "lastname", "email": "email", "title": "jobtitle",
                 "phone": "phone", "lifecycle": "lifecyclestage"},
    "deals": {"name": "dealname", "amount": "amount", "stage": "dealstage", "close_date": "closedate"},
}


def _number(value: str | None) -> int | float | None:
    if value in (None, ""):
        return None
    n = float(value)
    return int(n) if n.is_integer() else n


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

    def _converge_links(self, object_: str, want: dict[str, str | None]) -> int:
        """Makes each record's company links exactly `want`: adds the missing link, archives any other.

        Returns how many links it changed."""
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
        return sum(len(e["to"]) for e in extra) + len(missing)

    def _links(self, object_: str, ids: list[str]) -> dict[str, str]:
        """Record id -> its company id (the lowest, when HubSpot holds more than one)."""
        out = {}
        for chunk in _chunks(ids):
            found = self.http.request("POST", f"/crm/v4/associations/{object_}/companies/batch/read",
                                      json={"inputs": [{"id": i} for i in chunk]})["results"]
            out.update({r["from"]["id"]: min((str(t["toObjectId"]) for t in r["to"]), key=int)
                        for r in found if r["to"]})
        return out

    def _search(self, object_: str, batch: str) -> list[dict]:
        out, after = [], None
        while True:
            body = {"filterGroups": [{"filters": [{"propertyName": BATCH, "operator": "EQ", "value": batch}]}],
                    "properties": [*PROPS[object_].values(), SEED], "limit": SEARCH_PAGE,
                    "sorts": [{"propertyName": "hs_object_id", "direction": "ASCENDING"}]}
            if after:
                body["after"] = after
            page = self.http.request("POST", f"/crm/v3/objects/{object_}/search", json=body)
            out += page["results"]
            after = (page.get("paging") or {}).get("next", {}).get("after")
            if not after:
                return out
            if int(after) >= SEARCH_CAP:
                raise RuntimeError(f"HubSpot {object_}: batch {batch!r} has over {SEARCH_CAP} records, more than "
                                   "search can page through")

    def _to_neutral(self, object_: str, field_: str, value: str | None, stages: dict[str, str]):
        if value in (None, ""):
            return None
        if field_ == "industry":
            return next((k for k, m in self.mapping["industry"].items() if m["hubspot"] == value), value)
        if field_ == "stage":
            return next((k for k, i in stages.items() if i == value), value)
        if field_ in ("employees", "amount"):
            return _number(value)
        if field_ == "close_date":
            return value[:10]
        return value

    def _to_hubspot(self, field_: str, value, stages: dict[str, str]):
        if field_ == "industry":
            return self.mapping["industry"][value]["hubspot"]
        if field_ == "stage":
            return stages[value]
        if field_ == "close_date":
            return f"{value}T12:00:00Z"
        return value

    def pull(self, batch: str) -> System:
        """Every record tagged with `batch`, in neutral terms; contacts and deals carry their company's HubSpot id."""
        _, stages = self._stage_ids()
        out = {}
        for object_ in OBJECTS:
            out[object_] = [{"id": r["id"], "seed_key": r["properties"].get(SEED)}
                            | {f: self._to_neutral(object_, f, r["properties"].get(p), stages)
                               for f, p in PROPS[object_].items()}
                            for r in self._search(object_, batch)]
        for object_ in ("contacts", "deals"):
            links = self._links(object_, [r["id"] for r in out[object_]])
            for r in out[object_]:
                r["company"] = links.get(r["id"])
        return System(**out)

    def apply(self, fix: dict) -> str:
        """Writes one approved fix: "written", "already set", or "changed since diagnose" (the live value is no
        longer the one the fix was built on, so nothing is written and a person looks again)."""
        if fix["kind"] == "set_company" and fix["object"] == "contacts":
            current = self._links("contacts", [fix["id"]]).get(fix["id"])
            status = _status(current, fix["company_id"], fix["expected"])
            if status == "written":
                self._converge_links("contacts", {fix["id"]: fix["company_id"]})
            return status
        if fix["kind"] != "update":
            raise ValueError(f"HubSpot fixes of kind {fix['kind']!r} are made by a person, not applied")
        object_, field_ = fix["object"], fix["field"]
        prop, path = PROPS[object_][field_], f"/crm/v3/objects/{object_}/{fix['id']}"
        _, stages = self._stage_ids()
        live = self.http.request("GET", path, params={"properties": prop})["properties"].get(prop)
        status = _status(self._to_neutral(object_, field_, live, stages), fix["value"], fix["expected"])
        if status == "written":
            self.http.request("PATCH", path,
                              json={"properties": {prop: self._to_hubspot(field_, fix["value"], stages)}})
        return status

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


def _status(current, target, expected) -> str:
    if current == target:
        return "already set"
    return "written" if current == expected else "changed since diagnose"
