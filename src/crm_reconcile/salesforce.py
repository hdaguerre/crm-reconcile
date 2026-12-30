"""The only module that writes test data to Salesforce: sObject Collections upserts by the seed key external ID.

Reruns are safe: every record is upserted by CRM_Reconcile_Seed_Key__c. Writes send the duplicate-rule header with
allowSave=true so the planted duplicates load even once the Duplicate Rules are active.
"""
import requests

from .http import Http
from .seed import System

API_VERSION = "v62.0"
SEED, BATCH, HUBSPOT_ID = "CRM_Reconcile_Seed_Key__c", "CRM_Reconcile_Batch__c", "HubSpot_Id__c"
CHUNK = 200  # sObject Collections limit
ALLOW_DUPLICATES = {"Sforce-Duplicate-Rule-Header": "allowSave=true"}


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
