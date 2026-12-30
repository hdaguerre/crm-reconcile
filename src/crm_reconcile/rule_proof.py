"""Proves the Salesforce rules work: tries saves the rules should stop, without the allow-save header, and reports
what the org did. A save that goes through is tagged batch "proof" so the engine never reads it."""
from dataclasses import dataclass

from .http import Http, HttpError
from .salesforce import API_VERSION, BATCH


@dataclass
class Attempt:
    label: str
    sobject: str
    fields: dict
    expect: str | None  # the error code the org should answer with; None = observe only


def run(http: Http, attempts: list[Attempt]) -> list[dict]:
    results = []
    for a in attempts:
        r = {"label": a.label, "sobject": a.sobject, "name": a.fields.get("Name") or a.fields.get("Email"),
             "expect": a.expect, "rule": None, "matched": [], "saved_id": None}
        try:
            saved = http.request("POST", f"/services/data/{API_VERSION}/sobjects/{a.sobject}",
                                 json=a.fields | {BATCH: "proof"})
            r |= {"outcome": "SAVED", "saved_id": saved["id"], "message": ""}
        except HttpError as e:
            err = e.body[0] if isinstance(e.body, list) and e.body else {"errorCode": f"HTTP {e.status}",
                                                                         "message": str(e)}
            dup = err.get("duplicateResult") or {}
            r |= {"outcome": err["errorCode"], "message": err.get("message", ""), "rule": dup.get("duplicateRule"),
                  "matched": [m["record"]["Id"] for mr in dup.get("matchResults", []) for m in mr["matchRecords"]]}
        r["as_expected"] = None if a.expect is None else r["outcome"] == a.expect
        results.append(r)
    return results


def report(results: list[dict], when: str) -> str:
    verdict = {True: "yes", False: "NO", None: "observed"}
    lines = [f"# Salesforce rule proof, {when}", "",
             "Each row tries a save through the REST API **without** the allow-save header.", "",
             "| Attempt | Object | Record | Org answered | Rule | Matched | As expected |",
             "|---|---|---|---|---|---|---|"]
    for r in results:
        answer = f"SAVED {r['saved_id']}" if r["outcome"] == "SAVED" else r["outcome"]
        lines.append(f"| {r['label']} | {r['sobject']} | {r['name']} | {answer} | {r['rule'] or ''} | "
                     f"{', '.join(r['matched'])} | {verdict[r['as_expected']]} |")
    return "\n".join(lines) + "\n"


def attempts_for(http: Http, answer_key: dict) -> list[Attempt]:
    """Builds the attempts from the planted Salesforce duplicates and decoys in the answer key."""
    from .salesforce import SEED

    def get(sobject: str, key: str, fields: str) -> dict:
        return http.request("GET", f"/services/data/{API_VERSION}/sobjects/{sobject}/{SEED}/{key}",
                            params={"fields": fields})

    dups = [i for i in answer_key["issues"] if i["type"] == "duplicate" and i["system"] == "salesforce"]
    exact = next(i for i in dups if i["object"] == "companies" and not i["fuzzy"])
    fuzzy = next(i for i in dups if i["object"] == "companies" and i["fuzzy"])
    person = next(i for i in dups if i["object"] == "contacts")
    decoy = next(d for d in answer_key["decoys"] if d["kind"] == "similar_company_name")
    a = get("Account", exact["seed_keys"][0], "Name,Website")
    f = get("Account", fuzzy["seed_keys"][0], "Name")
    c = get("Contact", person["seed_keys"][0], "FirstName,LastName,Email,AccountId")
    d = get("Account", decoy["seed_keys"][0], "Name")
    return [
        Attempt("duplicate account: same website, name + ' Inc'", "Account",
                {"Name": a["Name"] + " Inc", "Website": a["Website"]}, expect="DUPLICATES_DETECTED"),
        Attempt("duplicate account: no website, name + ', Inc.'", "Account",
                {"Name": f["Name"] + ", Inc."}, expect="DUPLICATES_DETECTED"),
        Attempt("duplicate contact: same email, upper case", "Contact",
                {"FirstName": c["FirstName"], "LastName": c["LastName"], "Email": c["Email"].upper(),
                 "AccountId": c["AccountId"]}, expect="DUPLICATES_DETECTED"),
        Attempt("different company: similar name + ' Advisors', own website", "Account",
                {"Name": d["Name"] + " Advisors", "Website": "https://www.advisors-proof.example.com"}, expect=None),
        Attempt("new contact without an account", "Contact",
                {"FirstName": "Proof", "LastName": "Orphan", "Email": "proof.orphan@validation-proof.example.com"},
                expect="FIELD_CUSTOM_VALIDATION_EXCEPTION"),
    ]
