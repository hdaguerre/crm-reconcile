"""An in-memory HubSpot that honours the parts of the API the loader uses, including its batch limits."""
import re

SEED = "crm_reconcile_seed_key"


class FakeHubSpot:
    def __init__(self, pipeline_label: str, stage_labels: list[str]):
        self.properties = {o: set() for o in ("companies", "contacts", "deals")}
        self.records = {o: {} for o in ("companies", "contacts", "deals")}  # seed key -> {"id", "properties"}
        self.associations = set()  # (from_object, from_id, to_object, to_id)
        self.pipeline = {"id": "default", "label": pipeline_label,
                         "stages": [{"id": str(900 + i), "label": s} for i, s in enumerate(stage_labels)]}
        self.created = 0

    def __call__(self, method, path, body):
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
            for i in body["inputs"]:
                for t in i["to"]:
                    self.associations.discard((m[1], i["from"]["id"], m[2], t["id"]))
            return 204, {}, None
        if m := re.fullmatch(r"/crm/v4/associations/(\w+)/(\w+)/batch/associate/default", path):
            for i in body["inputs"]:
                self.associations.add((m[1], i["from"]["id"], m[2], i["to"]["id"]))
            return 200, {}, {"results": []}
        return 404, {}, {"message": f"fake has no {method} {path}"}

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
