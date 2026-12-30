"""An in-memory Salesforce for sObject Collections upsert by external ID, with its 200-record limit."""
import re

SEED = "CRM_Reconcile_Seed_Key__c"


class FakeSalesforce:
    def __init__(self):
        self.records = {t: {} for t in ("Account", "Contact", "Opportunity")}  # seed key -> fields (+ "Id")
        self.created = 0
        self.reject = set()  # seed keys to fail, to test error reporting

    def __call__(self, method, path, body):
        m = re.fullmatch(rf"/services/data/v\d+\.0/composite/sobjects/(\w+)/{SEED}", path)
        if not (m and method == "PATCH"):
            return 404, {}, [{"message": f"fake has no {method} {path}"}]
        if len(body["records"]) > 200:
            return 400, {}, [{"errorCode": "EXCEEDED_ID_LIMIT"}]
        return 200, {}, [self._upsert(m[1], r) for r in body["records"]]

    def _upsert(self, type_, r):
        assert r["attributes"]["type"] == type_
        key = r[SEED]
        if key in self.reject:
            return {"success": False, "errors": [{"statusCode": "FIELD_CUSTOM_VALIDATION_EXCEPTION",
                                                  "message": "rejected by fake"}]}
        fields = {k: v for k, v in r.items() if k != "attributes"}
        if isinstance(fields.get("Account"), dict):
            parent = self.records["Account"].get(fields.pop("Account")[SEED])
            if not parent:
                return {"success": False, "errors": [{"statusCode": "INVALID_FIELD", "message": "no such Account"}]}
            fields["AccountId"] = parent["Id"]
        store = self.records[type_]
        created = key not in store
        if created:
            self.created += 1
            store[key] = {"Id": f"{type_[:3]}{self.created:05d}"}
        store[key].update(fields)
        return {"id": store[key]["Id"], "success": True, "created": created, "errors": []}
