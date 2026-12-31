import copy
import json
from pathlib import Path

import pytest
import requests

from crm_reconcile.dashboard import APPROVABLE, render, serve
from crm_reconcile.engine import diagnose
from crm_reconcile.score import score
from snapshots import TODAY, generated
from test_engine import FakeJudge

OWNERSHIP = json.loads((Path(__file__).parent.parent / "ownership.json").read_text())


@pytest.fixture(scope="module")
def run():
    ds, snap = generated()
    d = diagnose(snap, FakeJudge(), OWNERSHIP, TODAY)
    findings = {"generated_at": "2026-12-30T23:00:00+00:00", "batch": "seed-v2", "today": TODAY.isoformat(),
                "records": {"hubspot": {"companies": 209, "contacts": 605, "deals": 150},
                            "salesforce": {"companies": 209, "contacts": 605, "deals": 150}},
                "judge": {"model": "anthropic/claude-opus-5.6", "pairs": d.judge_calls, "calls": d.judge_calls,
                          "cached": 4, "input_tokens": 0, "output_tokens": 0, "cost": 0.0,
                          "cold": {"input_tokens": 1384, "output_tokens": 268, "cost": 0.0109}},
                "findings": d.findings, "review": d.review}
    return findings, score(findings, {"issues": ds.answer_key, "decoys": ds.decoys})


def test_the_public_page_shows_the_result_every_finding_and_the_ownership_table_and_no_approve(run):
    findings, s = run
    page = render(findings, s, OWNERSHIP)
    assert f"{s['found']} of {s['planted']}" in page and "$0.0109" in page
    assert all(f'id="{f["id"]}"' in page for f in findings["findings"])
    assert all(why["why"] in page for o in ("companies", "contacts", "deals") for why in OWNERSHIP[o].values())
    assert 'data-approve="' not in page and '<meta name="approve-token"' not in page


def test_the_public_page_opens_on_the_readout_with_the_long_lists_closed(run):
    findings, s = run
    page = render(findings, s, OWNERSHIP)
    readout, everything = page.split('<details id="findings"', 1)
    assert not everything.startswith(" open")
    assert 'class="row"' not in readout
    assert readout.count('class="problem"') == 5
    assert "Lead" in readout and "synthetic" in readout.lower()


def test_the_example_deal_is_an_open_one_with_both_amounts(run):
    findings, s = run
    page = render(findings, s, OWNERSHIP)
    f = next(f for f in findings["findings"] if f.get("field") == "amount"
             and not f["records"][0]["detail"].startswith("closed"))
    card = page.split('data-problem="field_conflict"', 1)[1].split("</article>", 1)[0]
    assert all(f"${v:,}" in card for v in f["values"].values())


def test_the_page_gives_a_reader_checks_to_run_on_their_own_org(run):
    findings, s = run
    page = render(findings, s, OWNERSHIP)
    assert "FROM Contact WHERE AccountId = null" in page
    assert "IsClosed = false AND CloseDate &lt; TODAY" in page
    assert "Always use Salesforce" in page and "Two-way" in page


def test_a_run_without_one_of_the_problem_types_still_renders(run):
    findings, s = run
    findings = findings | {"findings": [f for f in findings["findings"] if f["type"] != "stale"]}
    assert render(findings, s, OWNERSHIP).count('class="problem"') == 4


def test_record_text_is_escaped(run):
    findings, s = run
    findings = copy.deepcopy(findings)
    findings["findings"][0]["records"][0]["label"] = "<script>alert(1)</script>"
    page = render(findings, s, OWNERSHIP)
    assert "<script>alert(1)" not in page and "&lt;script&gt;alert(1)" in page


def test_the_local_page_has_an_approve_button_for_each_fix_a_person_can_approve(run):
    findings, s = run
    page = render(findings, s, OWNERSHIP, local=True)
    approvable = [f for f in findings["findings"] if f["fix"] and f["fix"]["kind"] in APPROVABLE]
    assert page.count("data-approve=") == len(approvable) > 0


class FakeAdapter:
    def __init__(self):
        self.applied = []

    def apply(self, fix):
        self.applied.append(fix)
        return "written"


@pytest.fixture
def local(run):
    findings, _ = run
    adapters = {"hubspot": FakeAdapter(), "salesforce": FakeAdapter()}
    server = serve("<html>page</html>", findings, lambda: adapters, token="tok-123", port=0)
    yield server, findings, adapters
    server.close()


def _first(findings, kinds):
    return next(f for f in findings["findings"] if f["fix"] and f["fix"]["kind"] in kinds)


def test_approve_writes_one_approvable_fix_through_its_adapter(local):
    server, findings, adapters = local
    assert server.url.startswith("http://127.0.0.1:")
    page = requests.get(server.url)
    assert page.text == "<html>page</html>" and "tok-123" not in page.text  # the token only travels in the URL #fragment
    assert page.headers["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]
    f = _first(findings, {"update"})
    r = requests.post(server.url + "/approve", json={"id": f["id"]}, headers={"X-Approve-Token": "tok-123"})
    assert r.status_code == 200 and r.json() == {"id": f["id"], "status": "written"}
    assert adapters[f["fix"]["system"]].applied == [f["fix"]]


@pytest.mark.parametrize("case", ["merge", "unknown", "bad token", "foreign host"])
def test_approve_refuses_and_writes_nothing(local, case):
    server, findings, adapters = local
    fid = "F999" if case == "unknown" else (_first(findings, {"merge"}) if case == "merge"
                                            else _first(findings, {"update"}))["id"]
    headers = {"X-Approve-Token": "wrong" if case == "bad token" else "tok-123"}
    if case == "foreign host":
        headers["Host"] = "evil.example"
    r = requests.post(server.url + "/approve", json={"id": fid}, headers=headers)
    assert r.status_code == {"merge": 403, "unknown": 404, "bad token": 403, "foreign host": 403}[case]
    assert adapters["hubspot"].applied == adapters["salesforce"].applied == []
