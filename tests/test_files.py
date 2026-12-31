import csv
import json
import sys
from pathlib import Path

import pytest

from crm_reconcile import __main__ as cli
from crm_reconcile.engine import diagnose
from crm_reconcile.files import ExportError, read_exports
from exports import write_exports
from snapshots import TODAY, generated
from test_engine import FakeJudge

ROOT = Path(__file__).parent.parent
CONFIG, MAPPING, OWNERSHIP = (json.loads((ROOT / f).read_text())
                              for f in ("exports.json", "mapping.json", "ownership.json"))


def read(folder, **kw):
    return read_exports(folder, CONFIG, MAPPING, OWNERSHIP, **kw)


def edit(path: Path, change) -> None:
    """Rewrites one export: `change(rows)` gets the header and rows as lists and edits them in place."""
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    change(rows)
    with open(path, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(rows)


def drop(column):
    def change(rows):
        i = rows[0].index(column)
        for r in rows:
            del r[i]
    return change


def put(column, row, value):
    def change(rows):
        rows[row][rows[0].index(column)] = value
    return change


@pytest.fixture
def folder(tmp_path):
    return write_exports(generated()[1], tmp_path / "exports", MAPPING)


def _keys(findings):
    return sorted((f["type"], tuple(sorted(r["id"] for r in f["records"]))) for f in findings
                  if f["type"] != "unlinked")


def test_exports_give_the_same_problems_as_reading_the_two_systems(folder):
    direct = diagnose(generated()[1], FakeJudge(), OWNERSHIP, TODAY)
    ex = read(folder)
    assert _keys(diagnose(ex.snapshot, FakeJudge(), ex.ownership, TODAY).findings) == _keys(direct.findings)
    assert len(_keys(direct.findings)) == 40


def test_a_column_one_side_lacks_is_not_compared_and_the_report_says_so(folder):
    edit(folder / "salesforce" / "accounts.csv", drop("Phone"))
    ex = read(folder)
    assert "phone" not in ex.ownership["companies"] and "phone" in ex.ownership["contacts"]
    assert any("phone" in n and "accounts.csv" in n for n in ex.notes)


def test_a_missing_key_column_stops_and_names_the_file_and_the_headers_it_looked_for(folder):
    edit(folder / "salesforce" / "contacts.csv", drop("AccountId"))
    with pytest.raises(ExportError, match=r"salesforce/contacts\.csv.*AccountId"):
        read(folder)


def test_an_unknown_deal_stage_stops_and_names_it(folder):
    edit(folder / "hubspot" / "deals.csv", put("Deal Stage", 1, "Waiting on legal"))
    with pytest.raises(ExportError, match="Waiting on legal"):
        read(folder)


def test_an_unknown_industry_drops_industry_from_the_comparison(folder):
    edit(folder / "hubspot" / "companies.csv", put("Industry", 1, "Basket weaving"))
    ex = read(folder)
    assert "industry" not in ex.ownership["companies"]
    assert any("Basket weaving" in n for n in ex.notes)


def test_a_slashed_date_needs_the_reader_to_say_which_way_round_it_is(folder):
    edit(folder / "salesforce" / "opportunities.csv", put("CloseDate", 1, "3/4/2027"))
    with pytest.raises(ExportError, match="--dates"):
        read(folder)
    assert read(folder, dates="mdy").snapshot.salesforce.deals[0]["close_date"] == "2027-03-04"
    assert read(folder, dates="dmy").snapshot.salesforce.deals[0]["close_date"] == "2027-04-03"


@pytest.mark.parametrize("text,value", [("$1,234.50", 1234.5), ("USD 90,000", 90000), ("", None)])
def test_amounts_are_read_with_currency_and_thousands_marks(folder, text, value):
    edit(folder / "salesforce" / "opportunities.csv", put("Amount", 1, text))
    assert read(folder).snapshot.salesforce.deals[0]["amount"] == value


def test_an_amount_that_could_mean_two_numbers_stops(folder):
    edit(folder / "salesforce" / "opportunities.csv", put("Amount", 1, "1.234,50"))
    with pytest.raises(ExportError, match=r"opportunities\.csv.*1\.234,50"):
        read(folder)


def test_the_same_id_twice_stops(folder):
    edit(folder / "hubspot" / "companies.csv", lambda rows: rows.append(rows[1]))
    with pytest.raises(ExportError, match="twice"):
        read(folder)


def test_a_short_and_a_long_salesforce_id_are_the_same_account(folder):
    long, short = "001gK000027Z1a3QAC", "001gK000027Z1a3"
    old = {}
    def account(rows):
        old["id"] = rows[1][0]
        rows[1][0] = long
    edit(folder / "salesforce" / "accounts.csv", account)
    for name in ("contacts.csv", "opportunities.csv"):
        edit(folder / "salesforce" / name, lambda rows: [r.__setitem__(rows[0].index("AccountId"), short) for r in rows[1:]
                                                          if r[rows[0].index("AccountId")] == old["id"]])
    ex = read(folder)
    assert short in {r["id"] for r in ex.snapshot.salesforce.companies}


def test_contacts_and_deals_can_be_left_out_of_both_systems_but_not_of_one(folder):
    (folder / "hubspot" / "deals.csv").unlink()
    with pytest.raises(ExportError, match="deals"):
        read(folder)
    (folder / "salesforce" / "opportunities.csv").unlink()
    ex = read(folder)
    assert ex.snapshot.hubspot.deals == [] and any("deals" in n for n in ex.notes)


@pytest.fixture
def run_cli(monkeypatch, tmp_path):
    def offline(*a, **k):
        raise AssertionError("file mode without --judge must not open a connection")
    for name in ("HUBSPOT_TOKEN", "SF_DOMAIN", "SF_CLIENT_ID", "SF_CLIENT_SECRET", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("requests.sessions.Session.request", offline)
    monkeypatch.setattr(cli, "load_dotenv", lambda *a, **k: None)

    def go(folder, *args):
        out = tmp_path / "report"
        monkeypatch.setattr(sys, "argv", ["crm_reconcile", "diagnose-files", str(folder), "--today",
                                          TODAY.isoformat(), "--out", str(out), *args])
        cli.main()
        return out
    return go


def test_the_command_needs_no_keys_or_network_and_leaves_unsure_pairs_to_a_person(folder, run_cli):
    findings_file = ROOT / "out" / "findings.json"
    before = findings_file.read_bytes() if findings_file.exists() else None
    out = run_cli(folder)
    page = (out / "report.html").read_text()
    rows = list(csv.DictReader(open(out / "findings.csv", encoding="utf-8-sig", newline="")))
    assert sum(r["Problem"] != "Unsure: same company?" for r in rows) == 36  # the 4 fuzzy pairs go to a person
    assert sum(r["Problem"] == "Unsure: same company?" for r in rows) >= 4
    assert page.count('class="row"') == 36 and "Marford Labs, Inc." in page
    assert "planted" not in page and "data-approve=" not in page
    after = findings_file.read_bytes() if findings_file.exists() else None
    assert after == before  # `apply` reads that file: a file run must never feed it


def test_text_from_an_export_cant_run_in_the_report_or_the_spreadsheet(folder, run_cli):
    edit(folder / "hubspot" / "companies.csv", lambda rows: rows.append(
        ["999", '=HYPERLINK("http://evil.example","x")<script>alert(1)</script>', "only-here.example.com", "", "", "", ""]))
    out = run_cli(folder)
    assert "<script>alert(1)" not in (out / "report.html").read_text()
    cells = [c for row in csv.reader(open(out / "findings.csv", encoding="utf-8-sig", newline="")) for c in row]
    assert any("HYPERLINK" in c for c in cells) and not any(c.startswith("=") for c in cells)


def test_the_committed_example_runs(run_cli):
    out = run_cli(ROOT / "examples" / "exports")
    assert (out / "report.html").exists()
