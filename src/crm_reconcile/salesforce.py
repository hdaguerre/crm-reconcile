"""The only module that talks to Salesforce: sObject Collections upserts by the seed key external ID, pull and apply.

Reruns are safe: every record is upserted by CRM_Reconcile_Seed_Key__c. Writes send the duplicate-rule header with
allowSave=true so the planted duplicates load even once the Duplicate Rules are active. Pull reads only records
tagged with the given batch. Apply reads the current value first and writes only a change.
"""
import re

import requests

from .http import Http
from .seed import System

API_VERSION = "v62.0"
SEED, BATCH, HUBSPOT_ID = "CRM_Reconcile_Seed_Key__c", "CRM_Reconcile_Batch__c", "HubSpot_Id__c"
CHUNK = 200  # sObject Collections limit
ALLOW_DUPLICATES = {"Sforce-Duplicate-Rule-Header": "allowSave=true"}
SOBJECTS = {"companies": "Account", "contacts": "Contact", "deals": "Opportunity"}
FIELDS = {  # neutral field -> Salesforce field
    "companies": {"name": "Name", "domain": "Website", "phone": "Phone", "industry": "Industry",
                  "employees": "NumberOfEmployees", "city": "BillingCity"},
    "contacts": {"first_name": "FirstName", "last_name": "LastName", "email": "Email", "title": "Title",
                 "phone": "Phone"},
    "deals": {"name": "Name", "amount": "Amount", "stage": "StageName", "close_date": "CloseDate"},
}


def _number(value) -> int | float | None:
    if value is None:
        return None
    return int(value) if float(value).is_integer() else float(value)


def token(domain: str, client_id: str, client_secret: str) -> dict:
    """Client-credentials token from the org's My Domain (login.salesforce.com does not support this flow)."""
    r = requests.post(f"https://{domain.removeprefix('https://').rstrip('/')}/services/oauth2/token", timeout=30,
                      data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret})
    if r.status_code != 200:
        raise RuntimeError(f"Salesforce token: {r.status_code} {r.text[:300]}")
    return r.json()


class Salesforce:
    def __init__(self, http: Http, mapping: dict):
        self.http, self.mapping = http, mapping

    @classmethod
    def connect(cls, domain: str, client_id: str, client_secret: str, mapping: dict) -> "Salesforce":
        t = token(domain, client_id, client_secret)
        return cls(Http(t["instance_url"], {"Authorization": f"Bearer {t['access_token']}"}), mapping)

    def _account_ref(self, company: str | None) -> dict:
        if not company:  # explicit null: a reload must detach a contact whose company is gone
            return {"AccountId": None}
        return {"Account": {"attributes": {"type": "Account"}, SEED: company}}

    def _fields(self, type_: str, r: dict) -> dict:
        if type_ == "Account":
            return {"Name": r["name"], "Website": f"https://www.{r['domain']}" if r["domain"] else None,
                    "Phone": r["phone"], "Industry": self.mapping["industry"][r["industry"]]["salesforce"],
                    "NumberOfEmployees": r["employees"], "BillingCity": r["city"]}
        if type_ == "Contact":
            return {"FirstName": r["first_name"], "LastName": r["last_name"], "Email": r["email"],
                    "Title": r["title"], "Phone": r["phone"]} | self._account_ref(r["company"])
        return {"Name": r["name"], "Amount": r["amount"], "CloseDate": r["close_date"],
                "StageName": self.mapping["deal_stage"][r["stage"]]["salesforce"]} | self._account_ref(r["company"])

    def load(self, system: System, batch: str, hubspot_ids: dict[str, dict[str, str]],
             linked: dict[str, set[str]]) -> dict[str, dict[str, str]]:
        """Upserts accounts, then contacts, then opportunities. Linked records get the HubSpot id.

        Returns Salesforce ids by seed key. Raises on the first chunk with a rejected record.
        """
        ids = {}
        for object_, type_ in [("companies", "Account"), ("contacts", "Contact"), ("deals", "Opportunity")]:
            records = getattr(system, object_)
            ids[object_] = {}
            for i in range(0, len(records), CHUNK):
                chunk = records[i:i + CHUNK]
                body = [{"attributes": {"type": type_}, SEED: r["seed_key"], BATCH: batch} | self._fields(type_, r)
                        | ({HUBSPOT_ID: hubspot_ids[object_][r["seed_key"]]
                            if r["seed_key"] in linked.get(object_, ()) else None} if type_ != "Opportunity" else {})
                        for r in chunk]
                results = self.http.request("PATCH", f"/services/data/{API_VERSION}/composite/sobjects/{type_}/{SEED}",
                                            json={"allOrNone": False, "records": body}, headers=ALLOW_DUPLICATES)
                failed = [f"{r['seed_key']}: {'; '.join(e['message'] for e in res['errors'])}"
                          for r, res in zip(chunk, results) if not res["success"]]
                if failed:
                    raise RuntimeError(f"Salesforce {type_}: {len(failed)} rejected, first: {failed[0]}")
                ids[object_].update({r["seed_key"]: res["id"] for r, res in zip(chunk, results)})
        return ids

    def _to_neutral(self, field_: str, value):
        if value in (None, ""):
            return None
        if field_ == "industry":
            return next((k for k, m in self.mapping["industry"].items() if m["salesforce"] == value), value)
        if field_ == "stage":
            return next((k for k, m in self.mapping["deal_stage"].items() if m["salesforce"] == value), value)
        if field_ in ("employees", "amount"):
            return _number(value)
        return value

    def _to_salesforce(self, field_: str, value):
        if field_ == "industry":
            return self.mapping["industry"][value]["salesforce"]
        if field_ == "stage":
            return self.mapping["deal_stage"][value]["salesforce"]
        return value

    def _query(self, soql: str) -> list[dict]:
        page = self.http.request("GET", f"/services/data/{API_VERSION}/query", params={"q": soql})
        out = page["records"]
        while page.get("nextRecordsUrl"):
            page = self.http.request("GET", page["nextRecordsUrl"])
            out += page["records"]
        return out

    def pull(self, batch: str) -> System:
        """Every record tagged with `batch`, in neutral terms. Accounts keep the raw Website as `domain`; accounts
        and contacts carry `hubspot_id`; contacts and opportunities carry their Account id as `company`."""
        if not re.fullmatch(r"[\w.-]+", batch):
            raise ValueError(f"batch {batch!r}: letters, digits, dot, dash and underscore only")
        out = {}
        for object_, type_ in SOBJECTS.items():
            extra = [HUBSPOT_ID] if object_ != "deals" else []
            extra += ["AccountId"] if object_ != "companies" else []
            fields = ["Id", SEED, *FIELDS[object_].values(), *extra]
            rows = self._query(f"SELECT {', '.join(fields)} FROM {type_} WHERE {BATCH} = '{batch}'")
            out[object_] = []
            for row in rows:
                r = {"id": row["Id"], "seed_key": row[SEED]}
                r |= {f: self._to_neutral(f, row.get(sf)) for f, sf in FIELDS[object_].items()}
                if object_ != "companies":
                    r["company"] = row.get("AccountId")
                if object_ != "deals":
                    r["hubspot_id"] = row.get(HUBSPOT_ID)
                out[object_].append(r)
        return System(**out)

    def apply(self, fix: dict) -> str:
        """Writes one approved fix: "written", "already set", or "changed since diagnose" (the live value is no
        longer the one the fix was built on, so nothing is written and a person looks again). Edits go through the
        Duplicate Rules like any user's: if a fix would create a duplicate, Salesforce stops it."""
        object_ = fix["object"]
        if fix["kind"] == "update":
            field_, value = FIELDS[object_][fix["field"]], self._to_salesforce(fix["field"], fix["value"])
        elif fix["kind"] == "link" and object_ in ("companies", "contacts"):
            field_, value = HUBSPOT_ID, fix["hubspot_id"]
        elif fix["kind"] == "set_company" and object_ == "contacts":
            field_, value = "AccountId", fix["company_id"]
        else:
            raise ValueError(f"Salesforce fixes of kind {fix['kind']!r} are made by a person, not applied")
        path = f"/services/data/{API_VERSION}/sobjects/{SOBJECTS[object_]}/{fix['id']}"
        live = self.http.request("GET", path, params={"fields": field_}).get(field_)
        update = fix["kind"] == "update"
        current, target = (self._to_neutral(fix["field"], live), fix["value"]) if update else (live, value)
        if current == target:
            return "already set"
        if current != fix["expected"]:
            return "changed since diagnose"
        self.http.request("PATCH", path, json={field_: value})
        return "written"
