import re

from crm_reconcile.http import Http
from crm_reconcile.rule_proof import Attempt, report, run
from fake_server import FakeServer


def fake_org(method, path, body):
    if path.endswith("/sobjects/Account") and body["Name"].endswith(" Inc"):
        return 400, {}, [{"errorCode": "DUPLICATES_DETECTED", "message": "Use one of these records?",
                          "duplicateResult": {"duplicateRule": "Acct_Dups", "matchResults": [
                              {"matchRecords": [{"record": {"Id": "001A"}}]}]}}]
    if path.endswith("/sobjects/Contact") and "AccountId" not in body:
        return 400, {}, [{"errorCode": "FIELD_CUSTOM_VALIDATION_EXCEPTION", "message": "needs an account"}]
    return 201, {}, {"id": "001NEW", "success": True}


def test_each_attempt_is_reported_with_what_the_org_did_and_whether_it_was_expected():
    server = FakeServer(fake_org)
    try:
        results = run(Http(server.url, {}, sleep=lambda s: None), [
            Attempt("duplicate account", "Account", {"Name": "Korvana Health Inc"}, expect="DUPLICATES_DETECTED"),
            Attempt("contact without account", "Contact", {"LastName": "X"}, expect="FIELD_CUSTOM_VALIDATION_EXCEPTION"),
            Attempt("decoy", "Account", {"Name": "Korvana Health Partners"}, expect="DUPLICATES_DETECTED"),
            Attempt("observe only", "Account", {"Name": "Tellwick Labs Inc"}, expect=None),
        ])
    finally:
        server.close()
    assert [(r["outcome"], r["as_expected"]) for r in results] == [
        ("DUPLICATES_DETECTED", True), ("FIELD_CUSTOM_VALIDATION_EXCEPTION", True), ("SAVED", False),
        ("DUPLICATES_DETECTED", None)]
    assert results[0]["rule"] == "Acct_Dups" and results[0]["matched"] == ["001A"]
    assert results[2]["saved_id"] == "001NEW"
    text = report(results, when="2027-01-01T00:00:00Z")
    assert re.search(r"duplicate account.*DUPLICATES_DETECTED.*Acct_Dups.*yes", text)
    assert re.search(r"decoy.*SAVED 001NEW.*NO", text)
