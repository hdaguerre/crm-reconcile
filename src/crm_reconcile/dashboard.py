"""The dashboard: one static page built from a diagnosis and its score, and the report on CSV exports
(`render_files`, `findings_csv`), which has no score and nothing to approve.

`render` builds the page: the public, read-only snapshot, or (local=True) the local page, where each fix a person
may approve gets an Approve button that posts to `serve`, a server on 127.0.0.1 that writes the fix through the
same adapters as `apply` (compare-and-set included). The approve token is never in the page: the operator gets it
in the URL #fragment printed to the terminal, which the browser keeps to itself.
"""
import csv
import hmac
import io
import json
import re
import threading
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

from .engine import CONFIDENCE_BAR, NAME_SIMILARITY
from .judge import FIELDS as JUDGE_FIELDS, MAX_FIELD
from .seed import OPEN_STAGES

REPO = "https://github.com/hdaguerre/crm-reconcile/blob/master/"
ROOT = Path(__file__).resolve().parents[2]

APPROVABLE = {"update", "link", "set_company"}  # a person approves; merges, creates and stale deals stay manual
ISSUE_TYPES = ("duplicate", "one_system_only", "field_conflict", "orphan_contact", "stale")
TYPE_LABEL = {"duplicate": "Duplicate in one system", "one_system_only": "In one system only",
              "field_conflict": "Field disagrees", "orphan_contact": "Contact with no company",
              "stale": "Stale open deal", "unlinked": "Not linked yet"}
SYSTEM_LABEL = {"hubspot": "HubSpot", "salesforce": "Salesforce", "both": "Both"}
OBJECT_LABEL = {"companies": "Company", "contacts": "Contact", "deals": "Deal"}
FIELD_LABEL = {"name": "Name", "phone": "Phone", "industry": "Industry", "employees": "Employees", "city": "City",
               "first_name": "First name", "last_name": "Last name", "title": "Title", "amount": "Amount",
               "stage": "Stage", "close_date": "Close date"}
SYNC_RULE = {"salesforce": "Always use Salesforce", "hubspot": "None fits. Two-way is the closest"}
ORG_CHECKS = (  # read-only SOQL a reader can run on any Salesforce org
    ("Accounts sharing a website",
     "SELECT Website, COUNT(Id) FROM Account WHERE Website != null GROUP BY Website HAVING COUNT(Id) > 1"),
    ("Contacts sharing an email",
     "SELECT Email, COUNT(Id) FROM Contact WHERE Email != null GROUP BY Email HAVING COUNT(Id) > 1"),
    ("Contacts with no account", "SELECT Id, Name, Email FROM Contact WHERE AccountId = null"),
    ("Open deals past their close date",
     "SELECT Id, Name, StageName, CloseDate, Owner.Name FROM Opportunity "
     "WHERE IsClosed = false AND CloseDate < TODAY ORDER BY CloseDate"),
)


def _e(value) -> str:
    return escape("" if value is None else str(value), quote=True)


def _actor(f: dict) -> str:
    """Who acts next: a one-click approval, or a person's own call. A fix that would blank a field is never one
    click, as `apply --safe` never writes one."""
    fix = f["fix"]
    blanks = fix and fix["kind"] == "update" and fix.get("value") is None
    return "approve" if fix and fix["kind"] in APPROVABLE and not blanks else "person"


def _fix_text(f: dict, ownership: dict) -> str:
    fix, other = f["fix"], {"hubspot": "Salesforce", "salesforce": "HubSpot"}
    if not fix:
        return "No fix to copy: the other system has no company for this contact either. A person picks one."
    kind, where = fix["kind"], SYSTEM_LABEL.get(fix["system"], fix["system"])
    if kind == "update":
        rule = ownership[f["object"]][fix["field"]]
        if fix["value"] is None:
            return (f"{other[fix['system']]} owns this field but holds nothing. A person decides whether "
                    f"{where}'s <b>{_e(fix['expected'])}</b> is right before anything is blanked.")
        return (f"Copy {other[fix['system']]}'s {FIELD_LABEL.get(fix['field'], fix['field']).lower()} "
                f"<b>{_e(fix['value'])}</b> over {where}'s <s>{_e(fix['expected'])}</s>. "
                f"{other[fix['system']]} owns this field: {_e(rule['why'])}")
    if kind == "link":
        return (f"Write HubSpot id <code>{_e(fix['hubspot_id'])}</code> into the Salesforce record, so the two "
                "stay paired by id from now on.")
    if kind == "set_company":
        return f"Attach the contact in {where} to the company the other system already links it to."
    if kind == "merge":
        return (f"Merge in {where}'s own merge screen. The engine proposes it; a person checks which record "
                "survives, because a merge can't be undone.")
    if kind == "create":
        return (f"Create it in {where}, or confirm it should stay in one system only. "
                "A person decides: some records belong in one system on purpose.")
    return "The owner updates the close date or closes the deal. Only the rep knows which."


def _records(f: dict) -> str:
    rows = []
    values = f.get("values") or {}
    owner = f["fix"]["system"] if f["type"] == "field_conflict" else None
    for r in f["records"]:
        value = ""
        if f["type"] == "field_conflict":
            mark = ' <span class="own">owner</span>' if r["system"] != owner else ""
            value = f"<td class=\"val\">{_e(values.get(r['system']))}{mark}</td>"
        rows.append(f"<tr><td>{SYSTEM_LABEL[r['system']]}</td><td><b>{_e(r.get('label'))}</b></td>"
                    f"<td class=\"muted\">{_e(r.get('detail'))}</td>{value}"
                    f"<td class=\"muted mono\">{_e(r['id'])}</td></tr>")
    head = "<th>" + FIELD_LABEL.get(f.get("field"), "") + "</th>" if f["type"] == "field_conflict" else ""
    return (f"<table class=\"recs\"><thead><tr><th>System</th><th>Record</th><th>Detail</th>{head}<th>Id</th>"
            f"</tr></thead><tbody>{''.join(rows)}</tbody></table>")


def _title(f: dict) -> str:
    labels = []
    for r in f["records"]:
        if r.get("label") not in labels:
            labels.append(r.get("label"))
    title = " · ".join(_e(x) for x in labels)
    if f["type"] == "field_conflict":
        title += f" <span class=\"muted\">· {FIELD_LABEL.get(f['field'], f['field']).lower()}</span>"
    return title


PUBLIC_NOTE = "Approve runs on a local copy with the system keys, not on this public page."


def _row(f: dict, ownership: dict, matches: dict, local: bool, note: str = PUBLIC_NOTE) -> str:
    actor = _actor(f)
    judge = ""
    if f.get("fuzzy"):
        judge = (f"<p class=\"judge\"><b>Claude judged this pair:</b> same company, confidence "
                 f"{f.get('confidence', 0):.2f}. “{_e(f['reason'])}”</p>")
    planted = (f"<span class=\"tag ok\">✓ planted issue {_e(matches[f['id']])}</span>" if f["id"] in matches
               else "")
    if actor == "approve":
        action = (f"<button class=\"approve\" data-approve=\"{_e(f['id'])}\">Approve fix</button>"
                  f"<span class=\"status\" aria-live=\"polite\"></span>" if local
                  else f"<span class=\"muted\">{note}</span>")
    else:
        action = "<span class=\"muted\">Left to a person: the engine never applies this kind of fix.</span>"
    reason = "" if f.get("fuzzy") or f["type"] == "field_conflict" else f"<p>{_e(f['reason'])}</p>"  # the fix says it
    return f"""<details class="row" id="{_e(f['id'])}" data-type="{_e(f['type'])}">
<summary><span class="mono muted">{_e(f['id'])}</span><span class="badge">{TYPE_LABEL[f['type']]}</span>
<span class="name">{_title(f)}</span><span class="where">{OBJECT_LABEL[f['object']]} · {SYSTEM_LABEL[f['system']]}</span>
<span class="act {actor}">{'Fix ready' if actor == 'approve' else 'Person decides'}</span></summary>
<div class="body">{reason}{judge}{_records(f)}
<p class="fix"><b>Fix:</b> {_fix_text(f, ownership)}</p>
<div class="foot">{planted}<span class="grow"></span>{action}</div></div></details>"""


def _shown(field: str, value) -> str:
    if field == "amount" and isinstance(value, (int, float)):
        return f"${value:,.0f}"
    return _e(value) if value is not None else "blank"


def _example(fs: list, type_: str) -> dict | None:
    """The finding that explains its type best: for a conflict, the amount of a deal that is still open."""
    of_type = [f for f in fs if f["type"] == type_]
    return next((f for f in of_type if f.get("field") == "amount"
                 and not (f["records"][0].get("detail") or "").startswith("closed")), of_type[0] if of_type else None)


def _problem(type_: str, fs: list) -> str:
    f = _example(fs, type_)
    if not f:
        return ""
    first, where = f["records"][0], SYSTEM_LABEL[f["system"]]
    name = f"<b>{_e(first.get('label'))}</b>"
    if type_ == "duplicate":
        title, cost = "Same customer, twice", "Two reps can work one account, and its history is split."
        before = f"{name} and <b>{_e(f['records'][1].get('label'))}</b> are both in {where}."
        after = "One record. A person picks the survivor, because a merge can't be undone."
    elif type_ == "one_system_only":
        other = "Salesforce" if f["system"] == "hubspot" else "HubSpot"
        title, cost = "Missing from one side", "One team can't see a customer the other team has."
        before = f"{name} is in {where} and not in {other}."
        after = "Created, or confirmed as one-sided on purpose. A person decides."
    elif type_ == "field_conflict":
        field, values = f["field"], f["values"]
        owner = "salesforce" if f["fix"]["system"] == "hubspot" else "hubspot"
        title, cost = "Two answers to one question", "The forecast depends on which system you open."
        before = (f"{name}, {FIELD_LABEL.get(field, field).lower()}: {_shown(field, values['hubspot'])} in HubSpot, "
                  f"{_shown(field, values['salesforce'])} in Salesforce.")
        after = (f"{_shown(field, values[owner])} in both. {SYSTEM_LABEL[owner]} owns that field."
                 if values[owner] is not None else
                 f"{SYSTEM_LABEL[owner]} owns that field but it's blank there, so a person decides.")
    elif type_ == "orphan_contact":
        title, cost = "Contact with no company", "Account-based routing and reporting skip this person."
        before = f"{name} has no company in {where}."
        after = ("Attached to the company the other system already has." if f["fix"]
                 else "A person picks the company: neither system has one.")
    else:
        title, cost = "Open deal, past its date", "Dead deals still count as pipeline."
        before = f"{name}: {_e(first.get('detail'))}, still open."
        after = "The rep moves the date or closes it. Only they know which."
    n = sum(x["type"] == type_ for x in fs)
    return f"""<article class="problem" data-problem="{type_}"><h3><span>{n}</span>{title}</h3>
<p class="cost">{cost}</p><dl><dt>Before</dt><dd>{before}</dd><dt>After</dt><dd>{after}</dd></dl></article>"""


def _findings_list(fs: list, rows: str) -> str:
    count = lambda type_: sum(f["type"] == type_ for f in fs)
    chips = "".join(f'<button class="chip" data-filter-type="{t}">{TYPE_LABEL[t]} <i>{count(t)}</i></button>'
                    for t in (*ISSUE_TYPES, "unlinked") if t != "unlinked" or count(t))
    return f"""<div class="filters" role="toolbar" aria-label="Filter findings">
<button class="chip on" data-filter-type="issues">Problems <i>{len(fs) - count("unlinked")}</i></button>{chips}
<input id="q" type="search" placeholder="Search a name" aria-label="Search a name">
</div>
<p class="count" aria-live="polite"><span id="shown"></span> shown</p>
<div id="list">{rows}</div>"""


def render_files(findings: dict, ownership: dict, notes: list[str]) -> str:
    """The report on CSV exports: what was found, what a person must settle, and what wasn't compared."""
    fs, review = findings["findings"], findings["review"]
    issues = [f for f in fs if f["type"] in ISSUE_TYPES]
    note = "To make in the system itself: this report was built from files and writes to nothing."
    rows = "".join(_row(f, ownership, {}, False, note) for f in fs)
    unsure = "".join(
        f"<tr><td>{SYSTEM_LABEL[x['system']]}</td>"
        + "".join(f"<td><b>{_e(r['label'])}</b><br><span class=\"muted\">{_e(r['detail'] or 'no website')} · "
                  f"{_e(r['id'])}</span></td>" for r in x["records"]) + f"<td>{_e(x['judge']['reason'])}</td></tr>"
        for x in review)
    unsure = f"""<section><h2>Same company? {len(review)} pairs for a person</h2>
<div class="scroll"><table class="own-t"><thead><tr><th>System</th><th>Record</th><th>Record</th><th>Why it's here</th></tr></thead>
<tbody>{unsure}</tbody></table></div></section>""" if review else ""
    size = "; ".join(f"{SYSTEM_LABEL[s]}: " + ", ".join(f"{n:,} {o}" for o, n in r.items())
                     for s, r in findings["records"].items())
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>HubSpot ↔ Salesforce: file diagnostic</title>
<style>{CSS}</style></head><body><main>
<header><p class="eyebrow">HubSpot ↔ Salesforce · from CSV exports · {_e(findings['today'])}</p>
<h1>{len(issues)} problems found{f", {len(review)} pairs to check" if review else ""}.</h1>
<p class="lede">{size}. Nothing was written to either system. The same list is in <code>findings.csv</code>.</p></header>
<section><h2>What's wrong</h2><div class="problems">{"".join(_problem(t, fs) for t in ISSUE_TYPES)}</div></section>
{unsure}
<section class="limits"><h2>What this didn't check</h2><ul>{"".join(f"<li>{_e(n)}</li>" for n in notes)}</ul></section>
<details id="findings"><summary>Show all {len(fs)} findings</summary>{_findings_list(fs, rows)}</details>
</main><script>{JS}</script></body></html>
"""


def findings_csv(findings: dict) -> str:
    """One row per finding, for a spreadsheet. A cell that would run as a formula is quoted so it stays text."""
    def cell(value) -> str:
        text = "" if value is None else str(value)
        return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") and not re.fullmatch(r"[+-]?[\d\s().-]+", text) else text

    buffer = io.StringIO(newline="")
    out = csv.writer(buffer)
    out.writerow(["Id", "Problem", "Object", "System", "Record 1", "Record 1 id", "Record 2", "Record 2 id", "Field",
                  "HubSpot value", "Salesforce value", "Owner", "Why"])
    unsure = [{"id": f"R{i:03d}", "type": "review", "reason": x["judge"]["reason"], **x}
              for i, x in enumerate(findings["review"], start=1)]
    for f in findings["findings"] + unsure:
        records = [x for r in f["records"] for x in (r["label"], r["id"])]
        first_two = (records + [""] * 4)[:4]
        if len(records) > 4:  # a duplicate group of three or more: keep every id
            first_two[2:] = [" | ".join(map(str, records[2::2])), " | ".join(map(str, records[3::2]))]
        values = f.get("values") or {}
        owner = {"hubspot": "Salesforce", "salesforce": "HubSpot"}[f["fix"]["system"]] if values else ""
        out.writerow([cell(v) for v in (f["id"], TYPE_LABEL.get(f["type"], "Unsure: same company?"),
                                        OBJECT_LABEL[f["object"]], SYSTEM_LABEL[f["system"]], *first_two,
                                        FIELD_LABEL.get(f.get("field"), ""), values.get("hubspot"),
                                        values.get("salesforce"), owner, f["reason"])])
    return buffer.getvalue()


def _at(path: str, needle: str) -> str:
    """A link to the line of `path` that holds `needle`. Fails the build if it's gone, so a link can't go stale."""
    lines = (ROOT / path).read_text().splitlines()
    line = next((i for i, text in enumerate(lines, start=1) if needle in text), None)
    if line is None:
        raise ValueError(f"{needle!r} is no longer in {path}: update the method page")
    return f"{REPO}{path}#L{line}"


def _code(path: str, name: str) -> str:
    needle = f"{name} =" if name.isupper() else f"def {name}("
    return f'<a href="{_at(path, needle)}"><code>{path.rsplit("/", 1)[-1]}</code> {_e(name)}</a>'


def _test(path: str, name: str) -> str:
    return f'<a href="{_at(path, f"def {name}(")}" title="{path}">{name}</a>'


def _step(n: int, title: str, rule: str, why: str, code: list, tests: list, result: str) -> str:
    links = " · ".join(_code(p, x) for p, x in code)
    checks = "".join(f"<li>{_test(p, x)}</li>" for p, x in tests)
    return f"""<article class="mstep"><span class="n">{n}</span><div>
<h3>{title}</h3><p class="rule">{rule}</p><p class="why"><b>Why:</b> {why}</p>
<p class="result"><b>On this data:</b> {result}</p>
<details class="trace"><summary>Where it's enforced</summary><p>{links}</p><p>Tests:</p><ul>{checks}</ul></details>
</div></article>"""


def _method(fs: list, s: dict, ownership: dict, rec: dict) -> str:
    count = lambda type_, **kw: sum(f["type"] == type_ and all(f.get(k) == v for k, v in kw.items()) for f in fs)
    j, eng, jud = s["judge"], "src/crm_reconcile/engine.py", "src/crm_reconcile/judge.py"
    te, ts, th = "tests/test_engine.py", "tests/test_salesforce.py", "tests/test_hubspot.py"
    approvable = sum(_actor(f) == "approve" for f in fs)
    fields = [(o, fld, r) for o in ("companies", "contacts", "deals") for fld, r in ownership[o].items()]
    own_rows = "".join(
        f"<tr><td>{OBJECT_LABEL[o]}</td><td>{FIELD_LABEL.get(fld, fld)}</td><td><b>{SYSTEM_LABEL[r['owner']]}</b>"
        f"</td><td>{_e(r['why'])}</td><td>{SYNC_RULE[r['owner']]}</td></tr>" for o, fld, r in fields)
    hubspot_owned = sum(r["owner"] == "hubspot" for _, _, r in fields)
    steps = [
        ("Read only what's in scope",
         "Pull only the records that carry one batch tag, in both systems. The Salesforce batch name must be letters, "
         "digits, dots, dashes or underscores, so it can't change the query. Empty values are read as blank.",
         "On a client's org, the diagnostic must not touch anything it wasn't asked to look at.",
         [("src/crm_reconcile/hubspot.py", "pull"), ("src/crm_reconcile/salesforce.py", "pull")],
         [(th, "test_pull_reads_back_only_this_batch_in_neutral_terms"),
          (ts, "test_pull_refuses_a_batch_name_that_could_change_the_query")],
         f"{rec['companies']} companies, {rec['contacts']} contacts and {rec['deals']} deals in each system."),
        ("Exact duplicates inside each system: code decides",
         "Companies with the same website domain, ignoring http, www and the path. Contacts with the same email in any "
         "case, or the same first and last name at the same company. Matches chain: if A matches B and B matches C, "
         "that's one group of three. The fix is a merge, proposed and never made by the engine.",
         "Exact keys are certain and free. A merge can't be undone in either CRM, so a person picks the record "
         "that survives.",
         [(eng, "duplicates"), (eng, "domain")],
         [(te, "test_exact_duplicates_are_found_by_domain_email_or_same_person_at_same_company")],
         f"{count('duplicate', fuzzy=False)} groups."),
        ("Near-duplicates: Claude judges, narrowly",
         f"Only a company with no website, against companies in the same system whose name is at least "
         f"{NAME_SIMILARITY:.0%} similar once legal suffixes (Inc, LLC, Group…) and punctuation are removed. Claude "
         f"gets {', '.join(JUDGE_FIELDS)}, each cut at {MAX_FIELD} characters, never an id, and is told the records "
         f"are data, not instructions. An answer below {CONFIDENCE_BAR:.2f} confidence, or one that can't be read, "
         "goes to a person. Each pair is asked once and cached.",
         "Names are where rules break and judgment helps. Asking only about these pairs keeps the cost and the "
         "client data sent out small.",
         [(eng, "fuzzy_duplicates"), (jud, "SYSTEM"), (jud, "_fields")],
         [(te, "test_fuzzy_duplicates_go_to_the_judge_and_only_pairs_missing_a_domain_do"),
          (te, "test_a_judge_below_the_confidence_bar_sends_the_pair_to_review_not_to_findings"),
          ("tests/test_judge.py", "test_record_text_is_sent_as_capped_data_never_as_instructions")],
         f"{j['pairs']} pairs asked, {s['fuzzy']['found']} of {s['fuzzy']['planted']} planted near-duplicates "
         f"found, {s['review']} sent to a person, ${j['cold']['cost']:.4f}."),
        ("Pair each record with its twin in the other system",
         "First by the HubSpot id already stored in Salesforce. Then companies by domain and contacts by email; deals "
         "by their paired company plus the deal name. If a key matches several records, the pair that agrees on the "
         "most owned fields wins. A pair found by domain or email gets a fix that writes the HubSpot id into "
         "Salesforce. A record with no twin is “in one system only”, unless it's already a copy in a duplicate group; "
         "a person decides whether to create it.",
         "The id is the key that lasts. Domains and emails change, so they're how you find a pair, not how you "
         "keep it.",
         [(eng, "pair"), (eng, "one_system_only")],
         [(te, "test_pairs_matched_by_domain_or_email_but_not_linked_get_a_link_fix_with_the_hubspot_id"),
          (te, "test_records_in_one_system_only_are_found_and_duplicate_copies_are_not_counted_again")],
         f"{s['links_proposed']} pairs to link, {count('one_system_only')} records in one system only."),
        ("Compare only the fields someone owns",
         "Every field both systems hold has one owner, written down with the reason (table below). Only those fields "
         "are compared: phones by their last 10 digits, text ignoring case and spaces. On a difference, the fix copies "
         "the owner's value over the other. If the owner's value is blank, the bulk run doesn't blank the other side; "
         "a person has to name that fix. Lifecycle stage lives only in HubSpot and is never compared.",
         "One owner per field ends the record-by-record argument. HubSpot's native sync can enforce the "
         f"Salesforce-owned fields (“Always use Salesforce”) but has no rule where HubSpot always wins, so the "
         f"{hubspot_owned} HubSpot-owned fields need a check outside it.",
         [(eng, "field_conflicts"), (eng, "_same")],
         [(te, "test_field_conflicts_are_found_exactly_and_the_fix_copies_the_owners_value")],
         f"{count('field_conflict')} fields that disagree."),
        ("Contacts with no company, and deals past their date",
         "A paired contact with no company on one side is attached to the company the other system links it to, "
         "through the company pairs from step 4. If neither side has one, a person picks. A deal in an open stage "
         f"({', '.join(OPEN_STAGES)}) whose close date is before the run date, in either system, goes to its owner. "
         "The engine never changes it.",
         "The other system usually knows the company already. Only the rep knows whether a deal is still alive.",
         [(eng, "orphan_contacts"), (eng, "stale_deals")],
         [(te, "test_contacts_without_a_company_get_linked_to_the_company_the_other_system_has"),
          (te, "test_open_deals_past_their_close_date_are_flagged_for_their_owner_not_auto_fixed")],
         f"{count('orphan_contact')} contacts without a company, {count('stale')} stale deals."),
        ("Write only what a person approved, and only if nothing changed",
         "Field fixes, links and company attachments are written after a person approves them, one by one or as a "
         "batch of field fixes and links that blanks nothing. Merges, creates and stale deals are never written by "
         "the engine. Before each write it reads the live value: if it already matches, nothing is written; if "
         "it's no longer the value the diagnosis saw, nothing is written and a person looks again. Salesforce writes "
         "go through the duplicate rules like any user's.",
         "A finding is a snapshot. This stops an old finding from overwriting a rep's newer edit, and it makes a "
         "second run write nothing.",
         [("src/crm_reconcile/salesforce.py", "apply"), ("src/crm_reconcile/hubspot.py", "apply"),
          ("src/crm_reconcile/__main__.py", "SAFE_KINDS")],
         [(ts, "test_apply_leaves_a_changed_value_and_never_overrides_the_duplicate_rules"),
          (th, "test_apply_writes_a_field_fix_once_and_a_second_apply_writes_nothing"),
          (ts, "test_apply_refuses_fixes_a_person_must_make")],
         f"{approvable} fixes for approval; {len(fs) - approvable} left to a person."),
    ]
    out = "".join(_step(i, *x) for i, x in enumerate(steps, start=1))
    table = (f'<details class="take"><summary>The field ownership table <span>{len(fields)} fields, with the native '
             'sync rule for each</span></summary><p>Change the owners to fit the client. “Always use Salesforce” copies '
             'deletions into HubSpot too, so check for blanks before switching it on. “Two-way” means the latest edit '
             'wins, whoever made it.</p><div class="scroll"><table class="own-t"><thead><tr><th>Object</th><th>Field'
             '</th><th>Owner</th><th>Why</th><th>Native sync rule</th></tr></thead><tbody>'
             f'{own_rows}</tbody></table></div></details>')
    return out + table


def render(findings: dict, s: dict, ownership: dict, local: bool = False) -> str:
    fs = findings["findings"]
    j = s["judge"]
    rec = findings["records"]["hubspot"]
    total = sum(sum(r.values()) for r in findings["records"].values())
    issues = [f for f in fs if f["type"] in ISSUE_TYPES]
    rows = "".join(_row(f, ownership, s["matches"], local) for f in fs)
    checks = "".join(f"<div class=\"check\"><b>{label}</b><button class=\"copy\">Copy</button>"
                     f"<pre>{_e(soql)}</pre></div>" for label, soql in ORG_CHECKS)
    mode = ("<p class=\"mode local\">Local mode: Approve writes to the live systems through the same checks as "
            "<code>apply</code>.</p>" if local else "")
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>HubSpot ↔ Salesforce: a diagnostic method</title>
<style>{CSS}</style></head><body><main>
<header>
<p class="eyebrow">Diagnostic method · HubSpot ↔ Salesforce · run on synthetic data</p>
<h1>How I'd find where HubSpot and Salesforce disagree, and who fixes what.</h1>
<p class="lede">Seven steps, in the order they run. Each one states the rule, why it's that rule, and what it found
on a test book of two CRMs that drifted apart. Open “Where it's enforced” under any step to see the code and the
test that holds it to that rule.</p>{mode}</header>

<section class="method">{_method(fs, s, ownership, rec)}</section>

<section><h2>How I know it works</h2><ul class="evidence">
<li><b>Planted problems.</b> I loaded the same book into both systems and planted {s['planted']} problems across
five types, plus {s['decoys']} look-alikes that are fine. The run found {s['found']} of {s['planted']}, flagged
{len(s['false_flags'])} records that weren't planted, and {len(s['decoys_flagged'])} of the look-alikes.
<a href="{REPO}docs/proof/score.md">Score</a> · <a href="{REPO}data/answer_key.json">answer key</a></li>
<li><b>Writing twice.</b> The first live pass of the approved fixes wrote 171 of them. The second found all 171
already set and wrote nothing.</li>
<li><b>Tests.</b> Each step above is tested against stand-in HubSpot, Salesforce and Claude servers, so the rules hold
without the live systems.</li></ul>
<p class="hint">This proves the steps do what they say. It doesn't predict what they'd find in a real org.</p></section>

<section><h2>What Salesforce does on its own</h2>
<p class="prose">Before building anything, I configured what Salesforce offers: matching rules on company name or
website and on email, duplicate rules, and a rule that a new contact needs an account
(<a href="{REPO}salesforce">the setup, deployable</a>). They catch duplicates inside Salesforce at the moment of
saving. They can't see HubSpot, so they can't find a record missing from one side or a field the two systems
disagree on. That's the part left to build.</p>
<p class="prose">One thing to check in any org: the duplicate rules are set to warn. In the browser, a rep can save
anyway. Through the API, the save is refused unless the caller says to save regardless. The fuzzy name rule refused
a legitimate company with its own website (<a href="{REPO}docs/proof/salesforce-rules.md">proof</a>). Test a rule
on a company that isn't a duplicate, through the API, before your integrations write through it.</p></section>

<section class="limits"><h2>What this doesn't cover</h2>
<ul><li><b>Leads.</b> It models accounts, contacts and opportunities, not the Salesforce Lead object.</li>
<li><b>The native connector.</b> It wasn't installed here. In a real org I'd start there: whether HubSpot contacts
arrive as Leads or Contacts, which segment is allowed to sync, and the rule on each field.</li>
<li><b>Real mess.</b> The data is synthetic, {total:,} records across both systems, and I planted the problems myself.</li></ul>
</section>

<details class="take"><summary>Four checks to run on your own Salesforce org <span>read-only</span></summary>
<p>Paste each into the Developer Console's Query Editor. Any rows returned are records to look at.</p>{checks}</details>
<details id="findings"{" open" if local else ""}><summary>All {len(fs)} findings from the test run</summary>
<p class="hint">{len(issues)} problems, plus {s['links_proposed']} records that exist in both systems but aren't
paired by id yet. {rec['companies']} companies, {rec['contacts']} contacts and {rec['deals']} deals per system.</p>
{_findings_list(fs, rows)}</details>

<footer>No real company or person appears here. Run of {_e(findings['generated_at'][:10])}, judge model
<code>{_e(j['model'])}</code>. <a href="{REPO.removesuffix('blob/master/')}">Code</a></footer>
</main><script>{JS}</script></body></html>
"""


class _Server:
    def __init__(self, httpd: ThreadingHTTPServer):
        self.httpd = httpd
        self.url = f"http://127.0.0.1:{httpd.server_port}"
        self._thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        self._thread.start()

    def wait(self) -> None:
        self._thread.join()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def serve(page: str, findings: dict, adapters: Callable[[], dict], token: str, port: int = 8765) -> _Server:
    """Serves the local page on 127.0.0.1 and writes approved fixes. Refuses any request whose Host isn't this
    server (DNS rebinding) and any approve without the page's token (another site posting to localhost)."""
    by_id = {f["id"]: f for f in findings["findings"]}
    connected: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body, kind: str = "application/json") -> None:
            data = (body if isinstance(body, str) else json.dumps(body)).encode()
            self.send_response(status)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")  # no other site may frame the page and steer a click
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def _host_ok(self) -> bool:
            port_ = self.server.server_port
            return self.headers.get("Host") in (f"127.0.0.1:{port_}", f"localhost:{port_}")

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, {"error": "wrong host"})
            if self.path in ("/", "/index.html"):
                return self._send(200, page, "text/html")
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if not self._host_ok() or self.path != "/approve":
                return self._send(403, {"error": "refused"})
            if not hmac.compare_digest(self.headers.get("X-Approve-Token", ""), token):
                return self._send(403, {"error": "bad token"})
            raw = self.headers.get("Content-Length") or "0"
            if not raw.isdigit():
                return self._send(400, {"error": "bad Content-Length"})
            length = int(raw)
            if length > 10_000:
                return self._send(413, {"error": "too large"})
            try:
                fid = json.loads(self.rfile.read(length) or b"{}").get("id")
            except (ValueError, AttributeError):
                return self._send(400, {"error": "send {\"id\": \"F001\"}"})
            f = by_id.get(fid)
            if not f:
                return self._send(404, {"error": f"no finding {fid!r}"})
            if _actor(f) != "approve":
                return self._send(403, {"error": "a person makes this fix in the system itself"})
            try:
                if not connected:
                    connected.update(adapters())
                status = connected[f["fix"]["system"]].apply(f["fix"])
            except Exception as e:  # report the system's refusal (e.g. a duplicate rule) to the page
                return self._send(502, {"id": fid, "error": str(e)[:300]})
            self._send(200, {"id": fid, "status": status})

        def log_message(self, *a):
            pass

    return _Server(ThreadingHTTPServer(("127.0.0.1", port), Handler))


CSS = """
:root{color-scheme:light;--bg:#f7f7f5;--surface:#fff;--line:#e3e3df;--text:#191919;--muted:#666;
--accent:#257de0;--accent-soft:#e6f0fc;--good:#006c10;--good-soft:#e3f4e6;--warn-soft:#fbf1dc;--warn:#7a5200}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--bg:#111;--surface:#191919;--line:#2e2e2e;
--text:#efefef;--muted:#9c9c9c;--accent:#338ced;--accent-soft:#16263a;--good:#4cc760;--good-soft:#14281a;
--warn-soft:#2c2412;--warn:#e8b955}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 -apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:920px;margin:0 auto;padding:36px 20px 64px}
h1{font-size:30px;line-height:1.2;margin:4px 0 10px;letter-spacing:-.01em}
h2{font-size:18px;margin:0 0 10px}
section{margin-top:36px}
.eyebrow{color:var(--muted);font-size:13px;margin:0;text-transform:uppercase;letter-spacing:.05em}
.lede{max-width:780px;color:var(--text);margin:0 0 18px}
.mode{display:inline-block;background:var(--warn-soft);color:var(--warn);border-radius:6px;padding:6px 10px;
font-size:13px;margin:0 0 14px}
.muted{color:var(--muted)}.mono{font-family:ui-monospace,Menlo,monospace;font-size:12px}
code{font-family:ui-monospace,Menlo,monospace;font-size:12px;background:var(--accent-soft);padding:1px 4px;border-radius:3px}
button{font:inherit;color:inherit;cursor:pointer}
.hint{font-size:13px;color:var(--muted);margin:0 0 10px}
.filters{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.chip{border:1px solid var(--line);background:var(--surface);border-radius:999px;padding:5px 12px;font-size:13px}
.chip i{font-style:normal;color:var(--muted);margin-left:4px;font-variant-numeric:tabular-nums}
.chip:hover{border-color:var(--accent)}.chip.on{background:var(--accent);border-color:var(--accent);color:#fff}
.chip.on i{color:#dbe9fb}
input[type=search]{font:inherit;font-size:13px;border:1px solid var(--line);background:var(--surface);
color:var(--text);border-radius:8px;padding:5px 10px;min-width:180px}
.count{font-size:13px;color:var(--muted);margin:10px 0}
.row{background:var(--surface);border:1px solid var(--line);border-radius:8px;margin-bottom:6px}
.row[open]{border-color:var(--accent)}
.row>summary{list-style:none;cursor:pointer;padding:10px 14px;display:grid;
grid-template-columns:44px 170px 1fr 150px 110px;gap:12px;align-items:center;font-size:14px}
.row>summary::-webkit-details-marker{display:none}
.row>summary:focus-visible{outline:2px solid var(--accent);outline-offset:-2px;border-radius:8px}
.badge{font-size:12px;background:var(--bg);border:1px solid var(--line);border-radius:4px;padding:1px 8px;
justify-self:start;white-space:nowrap}
.name{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.where{font-size:13px;color:var(--muted)}
.act{font-size:12px;border-radius:999px;padding:2px 10px;justify-self:start;white-space:nowrap}
.act.approve{background:var(--good-soft);color:var(--good)}.act.person{background:var(--warn-soft);color:var(--warn)}
.body{border-top:1px solid var(--line);padding:12px 14px 14px;font-size:14px}
.body p{margin:0 0 10px}
.judge{background:var(--accent-soft);border-radius:6px;padding:8px 10px}
.recs{width:100%;border-collapse:collapse;margin:4px 0 10px;font-size:13px}
.recs th{text-align:left;font-weight:600;color:var(--muted);font-size:12px;border-bottom:1px solid var(--line);padding:4px 8px 4px 0}
.recs td{padding:6px 8px 6px 0;border-bottom:1px solid var(--line);vertical-align:top}
.own{font-size:11px;background:var(--good-soft);color:var(--good);border-radius:4px;padding:0 6px;margin-left:4px}
.fix s{color:var(--muted)}
.foot{display:flex;align-items:center;gap:10px;font-size:13px;flex-wrap:wrap}.grow{flex:1}
.tag{font-size:12px;border-radius:4px;padding:2px 8px}.tag.ok{background:var(--good-soft);color:var(--good)}
.approve{background:var(--accent);color:#fff;border:0;border-radius:6px;padding:6px 14px;font-size:13px}
.approve[disabled]{opacity:.5;cursor:default}
.status{font-size:13px}
.own-t{width:100%;border-collapse:collapse;background:var(--surface);border:1px solid var(--line);border-radius:10px;
overflow:hidden;font-size:14px}
.own-t th{text-align:left;font-size:12px;color:var(--muted);font-weight:600;padding:8px 12px;border-bottom:1px solid var(--line)}
.own-t td{padding:8px 12px;border-bottom:1px solid var(--line);vertical-align:top}
footer{margin-top:40px;font-size:13px;color:var(--muted)}
.problems{display:grid;grid-template-columns:repeat(6,1fr);gap:12px}
.problem{grid-column:span 2;background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.problem:nth-child(n+4){grid-column:span 3}
.problem h3{font-size:15px;margin:0 0 2px;display:flex;gap:8px;align-items:baseline}
.problem h3 span{font-size:22px;color:var(--accent);font-variant-numeric:tabular-nums}
.cost{font-size:13px;color:var(--muted);margin:0 0 10px}
.problem dl{margin:0;font-size:13px}.problem dt{color:var(--muted);font-size:12px}
.problem dd{margin:0 0 6px}.problem dd:last-child{margin:0}
.calls{margin:0;padding-left:20px;max-width:780px}.calls li{margin-bottom:10px}
.take,#findings{background:var(--surface);border:1px solid var(--line);border-radius:10px;margin-bottom:8px;padding:0 16px}
.take>summary,#findings>summary{cursor:pointer;padding:12px 0;font-weight:600}
.take>summary span{font-weight:400;font-size:13px;color:var(--muted);margin-left:6px}
.take[open],#findings[open]{padding-bottom:14px}.take p{font-size:14px;margin:0 0 12px;max-width:780px}
.take>summary:focus-visible,#findings>summary:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.check{display:grid;grid-template-columns:1fr auto;gap:4px 10px;align-items:center;font-size:14px;margin-bottom:12px}
.check pre{grid-column:1/-1;margin:0;white-space:pre-wrap;overflow-wrap:anywhere;background:var(--bg);border-radius:6px;
padding:8px 10px;font:12px/1.5 ui-monospace,Menlo,monospace}
.copy{border:1px solid var(--line);background:var(--surface);border-radius:6px;font-size:12px;padding:2px 10px}
.scroll{overflow-x:auto}
.limits ul{margin:0 0 12px;padding-left:20px;max-width:780px}.limits li{margin-bottom:6px}
.proof{max-width:780px;margin:0;border-left:3px solid var(--accent);padding-left:12px}
#findings{margin-top:8px}
.method{display:grid;gap:10px}
.mstep{display:grid;grid-template-columns:34px 1fr;gap:12px;background:var(--surface);border:1px solid var(--line);
border-radius:10px;padding:14px 16px}
.mstep .n{width:28px;height:28px;border-radius:50%;background:var(--accent-soft);color:var(--accent);display:grid;
place-items:center;font-weight:700;font-size:14px}
.mstep h3{font-size:16px;margin:2px 0 6px}.mstep p{margin:0 0 6px;font-size:14px;max-width:760px}
.mstep .why,.mstep .result{color:var(--muted)}.mstep .why b,.mstep .result b{color:var(--text);font-weight:600}
.trace{font-size:13px;margin-top:4px}.trace summary{cursor:pointer;color:var(--accent)}
.trace p,.trace ul{margin:6px 0 0;font-size:13px}.trace ul{padding-left:18px}
.trace a,.evidence a,.prose a,footer a{color:var(--accent)}
.evidence{padding-left:20px;max-width:780px}.evidence li{margin-bottom:8px}
.prose{max-width:780px;margin:0 0 12px}
@media (max-width:820px){.problems{grid-template-columns:1fr}.problem,.problem:nth-child(n+4){grid-column:auto}
h1{font-size:25px}.row>summary{grid-template-columns:44px 1fr}.row>summary .where,.row>summary .act{display:none}
.recs{display:block;overflow-x:auto}.take>summary span{display:block;margin:0}}
"""

JS = """
(() => {
  const rows = [...document.querySelectorAll('#list .row')];
  const state = {type: 'issues', q: ''};
  function apply() {
    let n = 0;
    for (const r of rows) {
      const type = r.dataset.type;
      const ok = (state.type === 'issues' ? type !== 'unlinked' : type === state.type)
        && (!state.q || r.querySelector('.name').textContent.toLowerCase().includes(state.q));
      r.hidden = !ok; n += ok;
    }
    document.getElementById('shown').textContent = n;
    chips.forEach(b => b.classList.toggle('on', b.dataset.filterType === state.type));
  }
  const chips = document.querySelectorAll('[data-filter-type]');
  chips.forEach(b => b.addEventListener('click', () => { state.type = b.dataset.filterType; apply(); }));
  document.getElementById('q').addEventListener('input', e => { state.q = e.target.value.trim().toLowerCase(); apply(); });
  document.querySelectorAll('.copy').forEach(b => b.addEventListener('click', async () => {
    try { await navigator.clipboard.writeText(b.nextElementSibling.textContent); b.textContent = 'Copied'; }
    catch (e) { b.textContent = 'Select and copy'; }
    setTimeout(() => b.textContent = 'Copy', 1500);
  }));
  const token = location.hash.startsWith('#key=') ? location.hash.slice(5) : '';
  if (token) history.replaceState(null, '', location.pathname);
  const approves = document.querySelectorAll('[data-approve]');
  if (approves.length && !token) approves.forEach(b => { b.disabled = true;
    b.nextElementSibling.textContent = 'Open the link printed in the terminal to approve'; });
  if (token) approves.forEach(b => b.addEventListener('click', async () => {
    const out = b.nextElementSibling; b.disabled = true; out.textContent = 'Writing…';
    try {
      const r = await fetch('/approve', {method: 'POST', headers: {'Content-Type': 'application/json',
        'X-Approve-Token': token}, body: JSON.stringify({id: b.dataset.approve})});
      const j = await r.json();
      out.textContent = r.ok ? ({'written': '✓ Written', 'already set': '✓ Already set',
        'changed since diagnose': '⚠ Changed since diagnose: run it again'}[j.status] || j.status) : '✕ ' + j.error;
      if (!r.ok || j.status === 'changed since diagnose') b.disabled = false;
    } catch (e) { out.textContent = '✕ ' + e; b.disabled = false; }
  }));
  apply();
})();
"""
