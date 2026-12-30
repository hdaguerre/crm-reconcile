"""An in-memory Salesforce for sObject Collections upsert by external ID, with its 200-record limit."""
import re
from urllib.parse import parse_qs, urlsplit

SEED = "CRM_Reconcile_Seed_Key__c"


class FakeSalesforce:
    def __init__(self):
        self.records = {t: {} for t in ("Account", "Contact", "Opportunity")}  # seed key -> fields (+ "Id")
        self.created = 0
        self.reject = set()  # seed keys to fail, to test error reporting
        self.writes = []  # (method, path) of every edit by record id
        self.pages = {}  # query locator -> remaining records

    def _by_id(self, id_):
        return next(((t, r) for t, store in self.records.items() for r in store.values() if r["Id"] == id_),
                    (None, None))

    def _page(self, records, fields):
        rows = [{"attributes": {}} | {f: r.get(f) for f in fields} for r in records[:200]]
        out = {"totalSize": len(records), "done": len(records) <= 200, "records": rows}
        if len(records) > 200:
            locator = f"01g{len(self.pages):05d}"
            self.pages[locator] = (records[200:], fields)
            out["nextRecordsUrl"] = f"/services/data/v62.0/query/{locator}"
        return 200, {}, out

    def __call__(self, method, path, body):
        url = urlsplit(path)
        path, query = url.path, parse_qs(url.query)
        if re.fullmatch(r"/services/data/v\d+\.0/query", path):
            soql = query["q"][0]
            m = re.fullmatch(r"SELECT (.+) FROM (\w+) WHERE CRM_Reconcile_Batch__c = '([\w.-]+)'", soql)
            if not m:
                return 400, {}, [{"errorCode": "MALFORMED_QUERY", "message": soql}]
            fields = [f.strip() for f in m[1].split(",")]
            hits = [r for r in self.records[m[2]].values() if r.get("CRM_Reconcile_Batch__c") == m[3]]
            return self._page(hits, fields)
        if m := re.fullmatch(r"/services/data/v\d+\.0/query/(\w+)", path):
            return self._page(*self.pages.pop(m[1]))
        if m := re.fullmatch(r"/services/data/v\d+\.0/sobjects/(\w+)/(\w+)", path):
            type_, record = self._by_id(m[2])
            if type_ != m[1]:
                return 404, {}, [{"errorCode": "NOT_FOUND"}]
            if method == "PATCH":
                self.writes.append((method, path))
                record.update(body)
                return 204, {}, None
            return 200, {}, {"attributes": {"type": type_}} | {f: record.get(f) for f in query["fields"][0].split(",")}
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
