"""An in-memory HubSpot that honours the parts of the API the loader uses, including its batch limits."""
import re
from urllib.parse import parse_qs, urlsplit

SEED, BATCH = "crm_reconcile_seed_key", "crm_reconcile_batch"


class FakeHubSpot:
    def __init__(self, pipeline_label: str, stage_labels: list[str]):
        self.properties = {o: set() for o in ("companies", "contacts", "deals")}
        self.records = {o: {} for o in ("companies", "contacts", "deals")}  # seed key -> {"id", "properties"}
        self.associations = set()  # (from_object, from_id, to_object, to_id)
        self.pipeline = {"id": "default", "label": pipeline_label,
                         "stages": [{"id": str(900 + i), "label": s} for i, s in enumerate(stage_labels)]}
        self.created = 0
        self.writes = []  # (method, path) of every write after load: edits and association changes

    def _by_id(self, object_, id_):
        return next((r for r in self.records[object_].values() if r["id"] == id_), None)

    @staticmethod
    def _out(properties, names):
        """HubSpot sends every property value back as a string."""
        return {n: None if properties.get(n) is None else str(properties[n]) for n in names}

    def __call__(self, method, path, body):
        url = urlsplit(path)
        path, query = url.path, parse_qs(url.query)
        if m := re.fullmatch(r"/crm/v3/objects/(\w+)/search", path):
            return self._search(m[1], body)
        if m := re.fullmatch(r"/crm/v3/objects/(\w+)/(\d+)", path):
            record = self._by_id(m[1], m[2])
            if not record:
                return 404, {}, {"message": "no such record"}
            if method == "PATCH":
                self.writes.append((method, path))
                record["properties"].update(body["properties"])
                return 200, {}, {"id": record["id"]}
            names = query.get("properties", [""])[0].split(",")
            return 200, {}, {"id": record["id"], "properties": self._out(record["properties"], names)}
        if m := re.fullmatch(r"/crm/v3/properties/(\w+)", path):
            if method == "GET":
                return 200, {}, {"results": [{"name": n} for n in sorted(self.properties[m[1]])]}
            self.properties[m[1]].add(body["name"])
            return 201, {}, body
        if path == "/crm/v3/pipelines/deals":
            return 200, {}, {"results": [self.pipeline]}
        if m := re.fullmatch(r"/crm/v3/objects/(\w+)/batch/upsert", path):
            return self._upsert(m[1], body)
        if m := re.fullmatch(r"/crm/v3/objects/(\w+)/batch/read", path):
            found = [self.records[m[1]][i["id"]] for i in body["inputs"] if i["id"] in self.records[m[1]]]
            return 200, {}, {"results": [{"id": r["id"], "properties": {SEED: r["properties"][SEED]}} for r in found]}
        if m := re.fullmatch(r"/crm/v4/associations/(\w+)/(\w+)/batch/read", path):
            results = []
            for i in body["inputs"]:
                to = [{"toObjectId": t} for (fo, f, to_, t) in sorted(self.associations)
                      if (fo, f, to_) == (m[1], i["id"], m[2])]
                if to:
                    results.append({"from": {"id": i["id"]}, "to": to})
            return 200, {}, {"results": results}
        if m := re.fullmatch(r"/crm/v4/associations/(\w+)/(\w+)/batch/archive", path):
            self.writes.append((method, path))
            for i in body["inputs"]:
                for t in i["to"]:
                    self.associations.discard((m[1], i["from"]["id"], m[2], t["id"]))
            return 204, {}, None
        if m := re.fullmatch(r"/crm/v4/associations/(\w+)/(\w+)/batch/associate/default", path):
            self.writes.append((method, path))
            for i in body["inputs"]:
                self.associations.add((m[1], i["from"]["id"], m[2], i["to"]["id"]))
            return 200, {}, {"results": []}
        return 404, {}, {"message": f"fake has no {method} {path}"}

    def _search(self, object_, body):
        if body.get("limit", 10) > 200:
            return 400, {}, {"message": "limit over 200"}
        (f,) = body["filterGroups"][0]["filters"]
        assert f["operator"] == "EQ"
        hits = sorted((r for r in self.records[object_].values()
                       if str(r["properties"].get(f["propertyName"])) == f["value"]), key=lambda r: int(r["id"]))
        start = int(body.get("after") or 0)
        page = hits[start:start + body["limit"]]
        out = {"total": len(hits), "results": [{"id": r["id"], "properties": self._out(r["properties"],
                                                                                   body["properties"])} for r in page]}
        if start + body["limit"] < len(hits):
            out["paging"] = {"next": {"after": str(start + body["limit"])}}
        return 200, {}, out

    def _upsert(self, object_, body):
        if len(body["inputs"]) > 100:
            return 400, {}, {"message": "batch over 100"}
        results = []
        for i in body["inputs"]:
            assert i["idProperty"] == SEED and SEED in self.properties[object_]
            store = self.records[object_]
            if i["id"] not in store:
                self.created += 1
                store[i["id"]] = {"id": str(10_000 + self.created), "properties": {}}
            store[i["id"]]["properties"].update(i["properties"] | {SEED: i["id"]})
            results.append({"id": store[i["id"]]["id"]})
        return 200, {}, {"results": results}
