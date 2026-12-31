import copy
import json
import re
from html import escape
from pathlib import Path

import pytest
import requests

from crm_reconcile.dashboard import APPROVABLE, ORG_CHECKS, REPO, render, render_files, serve
from crm_reconcile.engine import CONFIDENCE_BAR, NAME_SIMILARITY, diagnose
from crm_reconcile.judge import FIELDS as JUDGE_FIELDS, MAX_FIELD
from crm_reconcile.seed import OPEN_STAGES
from crm_reconcile.score import score
from snapshots import TODAY, generated
from test_engine import FakeJudge

ROOT = Path(__file__).parent.parent
OWNERSHIP = json.loads((ROOT / "ownership.json").read_text())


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


def test_the_public_page_is_the_method_with_the_findings_closed(run):
    findings, s = run
    page = render(findings, s, OWNERSHIP)
    method, everything = page.split('<details id="findings"', 1)
    assert not everything.startswith(" open") and 'class="row"' not in method
    assert method.count('class="mstep"') == 7
    assert "Lead" in method and "synthetic" in method.lower()


def test_the_public_page_has_a_checklist_a_reader_can_run_on_their_own_org(run):
    findings, s = run
    page = render(findings, s, OWNERSHIP)
    checklist = page.split('id="checklist"', 1)[1].split("</section>", 1)[0]
    assert page.index('class="mstep"') < page.index('id="checklist"')  # the seven checks lead the page
    assert "<details open" in checklist  # open by default, and the reader can fold it away
    assert checklist.count('class="check"') == len(ORG_CHECKS) == 8
    for check in ORG_CHECKS:
        assert escape(check["soql"]) in checklist and escape(check["hubspot"]) in checklist
    assert f'{REPO}docs/proof/org-checks.md"' in checklist and (ROOT / "docs/proof/org-checks.md").is_file()


def test_every_step_card_carries_its_detail_for_the_drawer(run):
    findings, s = run
    page = render(findings, s, OWNERSHIP)
    assert "<dialog" in page and 'aria-label="Close"' in page
    steps = [x.split("</article>", 1)[0] for x in page.split('class="mstep"')[1:]]
    assert all('class="detail"' in step and 'class="metric"' in step for step in steps)


def test_every_step_links_to_code_and_a_test_that_exist(run):
    findings, s = run
    page = render(findings, s, OWNERSHIP)
    for step in page.split('class="mstep"')[1:]:
        step = step.split("</article>", 1)[0]
        code = re.findall(rf'href="{re.escape(REPO)}(src/[^"#]+)(?:#L\d+)?"', step)
        tests = re.findall(rf'href="{re.escape(REPO)}(tests/[^"#]+)#L\d+"[^>]*>(test_\w+)<', step)
        assert code and tests, step[:120]
        assert all((ROOT / path).is_file() for path in code)
        for path, name in tests:
            assert f"def {name}(" in (ROOT / path).read_text(), name


def test_the_thresholds_on_the_page_are_the_ones_the_engine_uses(run):
    findings, s = run
    page = render(findings, s, OWNERSHIP)
    assert f"{NAME_SIMILARITY:.0%}" in page and f"{CONFIDENCE_BAR:.2f}" in page
    assert f"{MAX_FIELD} characters" in page and all(f in page for f in JUDGE_FIELDS)
    assert all(stage in page for stage in OPEN_STAGES)


def test_the_ownership_table_names_the_native_sync_rule_for_each_field(run):
    findings, s = run
    page = render(findings, s, OWNERSHIP)
    assert "Always use Salesforce" in page and "Two-way" in page


def test_the_file_report_shows_one_card_per_problem_type_found(run):
    findings, s = run
    report = render_files(findings, OWNERSHIP, [])
    assert report.count('class="problem"') == 5
    f = next(f for f in findings["findings"] if f.get("field") == "amount"
             and not f["records"][0]["detail"].startswith("closed"))
    card = report.split('data-problem="field_conflict"', 1)[1].split("</article>", 1)[0]
    assert all(f"${v:,}" in card for v in f["values"].values())
    no_stale = findings | {"findings": [f for f in findings["findings"] if f["type"] != "stale"]}
    assert render_files(no_stale, OWNERSHIP, []).count('class="problem"') == 4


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


def _blanking(findings):
    findings = copy.deepcopy(findings)
    f = next(f for f in findings["findings"] if f["fix"] and f["fix"]["kind"] == "update")
    f["fix"]["value"] = None
    return findings, f


def test_a_fix_that_would_blank_a_field_has_no_approve_button(run):
    findings, s = run
    findings, f = _blanking(findings)
    page = render(findings, s, OWNERSHIP, local=True)
    assert f'data-approve="{f["id"]}"' not in page


def test_approve_refuses_a_fix_that_would_blank_a_field(run):
    findings, _ = run
    findings, f = _blanking(findings)
    adapters = {"hubspot": FakeAdapter(), "salesforce": FakeAdapter()}
    server = serve("<html></html>", findings, lambda: adapters, token="tok-123", port=0)
    try:
        r = requests.post(server.url + "/approve", json={"id": f["id"]}, headers={"X-Approve-Token": "tok-123"})
        assert r.status_code == 403 and adapters[f["fix"]["system"]].applied == []
    finally:
        server.close()


@pytest.mark.parametrize("length", ["abc", "-1", "20000"])
def test_approve_answers_a_bad_content_length_at_once(local, length):
    server, _, adapters = local
    import http.client
    conn = http.client.HTTPConnection("127.0.0.1", int(server.url.rsplit(":", 1)[1]), timeout=3)
    conn.putrequest("POST", "/approve", skip_host=True)
    conn.putheader("Host", server.url.removeprefix("http://"))
    conn.putheader("X-Approve-Token", "tok-123")
    conn.putheader("Content-Length", length)
    conn.endheaders()
    assert conn.getresponse().status in (400, 413)
    assert adapters["hubspot"].applied == adapters["salesforce"].applied == []
