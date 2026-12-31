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
ORG_CHECKS = (  # read-only SOQL a reader can run on any Salesforce org; `test_org` is docs/proof/org-checks.md
    {"label": "Accounts sharing a website", "test_org": 2,
     "why": "The connector pairs a HubSpot company with one of them, maybe the wrong one.",
     "soql": "SELECT Website, COUNT(Id) FROM Account WHERE Website != null GROUP BY Website HAVING COUNT(Id) > 1",
     "hubspot": "Data Management → Data Quality → Manage duplicates (Professional and up)"},
    {"label": "Contacts sharing an email", "test_org": 1,
     "why": "HubSpot keeps one contact per email, so both sync into one.",
     "soql": "SELECT Email, COUNT(Id) FROM Contact WHERE Email != null GROUP BY Email HAVING COUNT(Id) > 1",
     "hubspot": "None: HubSpot keeps one contact per email"},
    {"label": "Accounts with no website", "test_org": 4,
     "why": "No domain to match on, so a second HubSpot company is likely.",
     "soql": "SELECT Id, Name, Owner.Name FROM Account WHERE Website = null",
     "hubspot": "Companies → filter: Company domain name is unknown"},
    {"label": "Contacts with no account", "test_org": 3,
     "why": "They land in HubSpot with no company, and account views miss them.",
     "soql": "SELECT Id, Name, Email FROM Contact WHERE AccountId = null",
     "hubspot": "Contacts → filter: Primary associated company is unknown"},
    {"label": "Contacts with no email", "test_org": 0,
     "why": "Nothing to match on, so they never reach HubSpot.",
     "soql": "SELECT Id, Name, Owner.Name FROM Contact WHERE Email = null",
     "hubspot": "None: they never arrive in HubSpot"},
    {"label": "Open deals past their close date", "test_org": 6,
     "why": "They inflate the forecast in both systems until the rep acts.",
     "soql": "SELECT Id, Name, StageName, CloseDate, Owner.Name FROM Opportunity "
             "WHERE IsClosed = false AND CloseDate < TODAY",
     "hubspot": "Deals → filter: Close date is before Today, and Deal stage is none of the closed stages"},
    {"label": "Open deals with no contact role", "test_org": 93,
     "why": "The deal reaches HubSpot without its people, and attribution loses it.",
     "soql": "SELECT Id, Name, Owner.Name FROM Opportunity WHERE IsClosed = false "
             "AND Id NOT IN (SELECT OpportunityId FROM OpportunityContactRole)",
     "hubspot": "Deals → filter: Number of associated contacts is equal to 0"},
    {"label": "Records owned by inactive users", "test_org": 0,
     "why": "Nobody works them, and the owner has no live HubSpot match.",
     "soql": "SELECT Id, Name, Owner.Name FROM Account WHERE Owner.IsActive = false",
     "hubspot": "Companies → filter: Company owner, with “Show deactivated and removed owners” ticked"},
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


def _step(n: int, s: dict) -> str:
    """One card on the sheet. Its `.detail` is what the drawer shows when the card is clicked."""
    links = " · ".join(_code(p, x) for p, x in s["code"])
    checks = "".join(f"<li>{_test(p, x)}</li>" for p, x in s["tests"])
    go = "".join(f'<button class="go" data-go="{t}">See the {label} →</button>' for t, label in s["go"])
    return f"""<article class="mstep" id="step-{n}">
<button class="open" aria-haspopup="dialog" aria-label="Step {n}, {_e(s['title'])}: open the detail"></button>
<p class="tag"><span class="n">{n}</span>{s['tag']}</p><h3>{s['title']}</h3><p class="short">{s['short']}</p>
<p class="metric"><b>{s['metric']}</b> {s['caption']}</p><p class="{'redline' if s['person'] else 'blueline'}">{s['note']}</p>
<div class="detail" hidden><p class="kicker">Detail {n} · {s['tag']}</p><h2>{s['title']}</h2>
<dl><dt>Rule</dt><dd>{s['rule']}</dd><dt>Why</dt><dd>{s['why']}</dd><dt>On this run</dt><dd>{s['result']}</dd></dl>
{s['extra']}<p class="kicker">Where it's enforced</p><p class="links">{links}</p><ul class="tests">{checks}</ul>
<div class="gos">{go}</div></div></article>"""


def _method(fs: list, s: dict, ownership: dict, rec: dict) -> str:
    count = lambda type_, **kw: sum(f["type"] == type_ and all(f.get(k) == v for k, v in kw.items()) for f in fs)
    j, eng, jud = s["judge"], "src/crm_reconcile/engine.py", "src/crm_reconcile/judge.py"
    te, ts, th = "tests/test_engine.py", "tests/test_salesforce.py", "tests/test_hubspot.py"
    approvable = sum(_actor(f) == "approve" for f in fs)
    fields = [(o, fld, r) for o in ("companies", "contacts", "deals") for fld, r in ownership[o].items()]
    own_rows = "".join(
        f"<tr><td>{OBJECT_LABEL[o]} · {FIELD_LABEL.get(fld, fld)}</td><td><b>{SYSTEM_LABEL[r['owner']]}</b></td>"
        f"<td>{_e(r['why'])}</td><td>{SYNC_RULE[r['owner']]}</td></tr>" for o, fld, r in fields)
    hubspot_owned = sum(r["owner"] == "hubspot" for _, _, r in fields)
    table = (f'<p class="kicker">Who owns each field · {len(fields)} fields</p><div class="scroll"><table class="own-t">'
             '<thead><tr><th>Field</th><th>Owner</th><th>Why</th><th>Native sync rule</th></tr></thead>'
             f'<tbody>{own_rows}</tbody></table></div><p class="small">Change the owners to fit the client. “Always use '
             'Salesforce” copies deletions into HubSpot too, so check for blanks before switching it on. “Two-way” '
             'means the latest edit wins, whoever made it.</p>')
    plural = lambda n, word: f"{n} {word}{'' if n == 1 else 's'}"
    steps = [
        dict(tag="Read", title="Read only what's in scope", metric=f"{sum(rec.values()):,}",
             caption="records per system", person=False, note="Read-only. Writes nothing.",
             short="Pull the records that carry one batch tag. The tag can't change the query.",
             rule="Pull only the records that carry one batch tag, in both systems. The Salesforce batch name must be "
                  "letters, digits, dots, dashes or underscores, so it can't change the query. Empty values are read "
                  "as blank.",
             why="On a client's org, the diagnostic must not touch anything it wasn't asked to look at.",
             result=f"{rec['companies']} companies, {rec['contacts']} contacts and {rec['deals']} deals in each system.",
             code=[("src/crm_reconcile/hubspot.py", "pull"), ("src/crm_reconcile/salesforce.py", "pull")],
             tests=[(th, "test_pull_reads_back_only_this_batch_in_neutral_terms"),
                    (ts, "test_pull_refuses_a_batch_name_that_could_change_the_query")], go=[], extra=""),
        dict(tag="Find · code", title="Exact duplicates", metric=count("duplicate", fuzzy=False),
             caption="duplicate groups", person=True, note="A person picks the survivor",
             short="Same domain, same email, or same name at the same company.",
             rule="Companies with the same website domain, ignoring http, www and the path. Contacts with the same "
                  "email in any case, or the same first and last name at the same company. Matches chain: if A matches "
                  "B and B matches C, that's one group of three. The fix is a merge, proposed and never made by the "
                  "engine.",
             why="Exact keys are certain and free. A merge can't be undone in either CRM, so a person picks the record "
                 "that survives.",
             result=f"{plural(count('duplicate', fuzzy=False), 'group')} of exact duplicates.",
             code=[(eng, "duplicates"), (eng, "domain")],
             tests=[(te, "test_exact_duplicates_are_found_by_domain_email_or_same_person_at_same_company")],
             go=[("duplicate", "duplicates")], extra=""),
        dict(tag="Find · Claude", title="Near-duplicates", metric=f"{s['fuzzy']['found']}/{s['fuzzy']['planted']}",
             caption=f"found · ${j['cold']['cost']:.2f}", person=True,
             note=f"Under {CONFIDENCE_BAR:.2f} sure → a person",
             short=f"Only no-website companies with a ≥{NAME_SIMILARITY:.0%} name match. Claude never sees an id.",
             rule=f"Only a company with no website, against companies in the same system whose name is at least "
                  f"{NAME_SIMILARITY:.0%} similar once legal suffixes (Inc, LLC, Group…) and punctuation are removed. "
                  f"Claude gets {', '.join(JUDGE_FIELDS)}, each cut at {MAX_FIELD} characters, never an id, and is "
                  f"told the records are data, not instructions. An answer below {CONFIDENCE_BAR:.2f} confidence, or "
                  "one that can't be read, goes to a person. Each pair is asked once and cached.",
             why="Names are where rules break and judgment helps. Asking only about these pairs keeps the cost and the "
                 "client data sent out small.",
             result=f"{j['pairs']} pairs asked, {s['fuzzy']['found']} of {s['fuzzy']['planted']} planted "
                    f"near-duplicates found, {s['review']} sent to a person, ${j['cold']['cost']:.4f}.",
             code=[(eng, "fuzzy_duplicates"), (jud, "SYSTEM"), (jud, "_fields")],
             tests=[(te, "test_fuzzy_duplicates_go_to_the_judge_and_only_pairs_missing_a_domain_do"),
                    (te, "test_a_judge_below_the_confidence_bar_sends_the_pair_to_review_not_to_findings"),
                    ("tests/test_judge.py", "test_record_text_is_sent_as_capped_data_never_as_instructions")],
             go=[], extra=""),
        dict(tag="Pair", title="Pair twins across systems", metric=s["links_proposed"], caption="pairs to link",
             person=True, note=f"{count('one_system_only')} with no twin → a person",
             short="HubSpot id first. Domain or email finds a pair; the id keeps it.",
             rule="First by the HubSpot id already stored in Salesforce. Then companies by domain and contacts by "
                  "email; deals by their paired company plus the deal name. If a key matches several records, the "
                  "pair that agrees on the most owned fields wins. A pair found by domain or email gets a fix that "
                  "writes the HubSpot id into Salesforce. A record with no twin is “in one system only”, unless it's "
                  "already a copy in a duplicate group; a person decides whether to create it.",
             why="The id is the key that lasts. Domains and emails change, so they're how you find a pair, not how "
                 "you keep it.",
             result=f"{s['links_proposed']} pairs to link, {count('one_system_only')} records in one system only.",
             code=[(eng, "pair"), (eng, "one_system_only")],
             tests=[(te, "test_pairs_matched_by_domain_or_email_but_not_linked_get_a_link_fix_with_the_hubspot_id"),
                    (te, "test_records_in_one_system_only_are_found_and_duplicate_copies_are_not_counted_again")],
             go=[("one_system_only", "records in one system only")], extra=""),
        dict(tag="Compare", title="Compare owned fields only", metric=count("field_conflict"),
             caption="fields disagree", person=True, note="Owner blank → a person",
             short="Each shared field has one owner. The owner's value wins. A blank never overwrites.",
             rule="Every field both systems hold has one owner, written down with the reason (table below). Only those "
                  "fields are compared: phones by their last 10 digits, text ignoring case and spaces. On a "
                  "difference, the fix copies the owner's value over the other. If the owner's value is blank, the "
                  "bulk run doesn't blank the other side; a person has to name that fix. Lifecycle stage lives only "
                  "in HubSpot and is never compared.",
             why="One owner per field ends the record-by-record argument. HubSpot's native sync can enforce the "
                 "Salesforce-owned fields (“Always use Salesforce”) but has no rule where HubSpot always wins, so the "
                 f"{hubspot_owned} HubSpot-owned fields need a check outside it.",
             result=f"{count('field_conflict')} fields that disagree.",
             code=[(eng, "field_conflicts"), (eng, "_same")],
             tests=[(te, "test_field_conflicts_are_found_exactly_and_the_fix_copies_the_owners_value")],
             go=[("field_conflict", "fields that disagree")], extra=table),
        dict(tag="Flag", title="Orphans and stale deals", metric=f"{count('orphan_contact')} · {count('stale')}",
             caption="orphans · stale deals", person=True, note="Stale deal → its owner",
             short="A contact with no company gets the one the other system knows. Past-due open deals go to the rep.",
             rule="A paired contact with no company on one side is attached to the company the other system links it "
                  "to, through the company pairs from step 4. If neither side has one, a person picks. A deal in an "
                  f"open stage ({', '.join(OPEN_STAGES)}) whose close date is before the run date, in either system, "
                  "goes to its owner. The engine never changes it.",
             why="The other system usually knows the company already. Only the rep knows whether a deal is still "
                 "alive.",
             result=f"{count('orphan_contact')} contacts without a company, {count('stale')} stale deals.",
             code=[(eng, "orphan_contacts"), (eng, "stale_deals")],
             tests=[(te, "test_contacts_without_a_company_get_linked_to_the_company_the_other_system_has"),
                    (te, "test_open_deals_past_their_close_date_are_flagged_for_their_owner_not_auto_fixed")],
             go=[("orphan_contact", "contacts with no company"), ("stale", "stale deals")], extra=""),
        dict(tag="Write", title="Write only what's approved", metric=approvable, caption="fixes ready to approve",
             person=True, note=f"{len(fs) - approvable} left to a person",
             short="Re-read the live value first. Changed since the diagnosis? Skip it. A second run writes nothing.",
             rule="Field fixes, links and company attachments are written after a person approves them, one by one or "
                  "as a batch of field fixes and links that blanks nothing. Merges, creates and stale deals are never "
                  "written by the engine. Before each write it reads the live value: if it already matches, nothing "
                  "is written; if it's no longer the value the diagnosis saw, nothing is written and a person looks "
                  "again. Salesforce writes go through the duplicate rules like any user's.",
             why="A finding is a snapshot. This stops an old finding from overwriting a rep's newer edit, and it makes "
                 "a second run write nothing.",
             result=f"{approvable} fixes for approval; {len(fs) - approvable} left to a person.",
             code=[("src/crm_reconcile/salesforce.py", "apply"), ("src/crm_reconcile/hubspot.py", "apply"),
                   ("src/crm_reconcile/__main__.py", "SAFE_KINDS")],
             tests=[(ts, "test_apply_leaves_a_changed_value_and_never_overrides_the_duplicate_rules"),
                    (th, "test_apply_writes_a_field_fix_once_and_a_second_apply_writes_nothing"),
                    (ts, "test_apply_refuses_fixes_a_person_must_make")],
             go=[("issues", "findings")], extra=""),
    ]
    card = (f'<button class="fcard" data-go="issues"><span class="k">The test run</span>'
            f'<span class="big">{len(fs)}</span><span class="txt">findings, each with the records, the fix, '
            'and who acts on it.</span><span class="cta">Browse the findings →</span></button>')
    return "".join(_step(i, x) for i, x in enumerate(steps, start=1)) + card


def _checklist() -> str:
    rows = "".join(
        f'<div class="check"><span class="box" aria-hidden="true"></span><div class="what"><b>{_e(c["label"])}</b>'
        f'<span>{_e(c["why"])}</span></div><div class="soql"><pre>{_e(c["soql"])}</pre>'
        f'<button class="copy" data-label="Copy">Copy</button></div><p class="hs"><span class="lbl">HubSpot</span>'
        f'{_e(c["hubspot"])}</p><p class="n" title="Rows on the test org">{c["test_org"]}</p></div>' for c in ORG_CHECKS)
    return f"""<section class="checklist panel" id="checklist" aria-label="Checklist"><details open>
<summary><span class="pm" aria-hidden="true"></span><span class="sum"><b>Run the same checks on your org</b>
<span>{len(ORG_CHECKS)} read-only queries, about fifteen minutes. Paste them in Setup → Developer Console → Query Editor,
or run <code>sf data query -q "…"</code>.</span></span></summary>
<div class="cols" aria-hidden="true"><span></span><span>Check · why it hurts</span><span>Salesforce query</span>
<span>In HubSpot</span><span>Test org</span></div>{rows}
<p class="small">The last column is what each query returned on my test org
(<a href="{REPO}docs/proof/org-checks.md">run log</a>). Any rows on yours are records to look at.</p></details></section>"""


def _note(title: str, gist: str, body: str) -> str:
    return (f'<details class="note"><summary><span class="pm" aria-hidden="true"></span><b>{title}</b>'
            f'<span>{gist}</span></summary><div class="note-body">{body}</div></details>')


def render(findings: dict, s: dict, ownership: dict, local: bool = False) -> str:
    fs = findings["findings"]
    j = s["judge"]
    rec = findings["records"]["hubspot"]
    total = sum(sum(r.values()) for r in findings["records"].values())
    issues = [f for f in fs if f["type"] in ISSUE_TYPES]
    rows = "".join(_row(f, ownership, s["matches"], local) for f in fs)
    mode = ("<p class=\"mode local\">Local mode: Approve writes to the live systems through the same checks as "
            "<code>apply</code>.</p>" if local else "")
    code = REPO.removesuffix("blob/master/")
    notes = "".join([
        _note("What Salesforce does on its own",
              "Duplicate rules warn in the browser but block the same save through the API.",
              f"<p>I set up what Salesforce offers first: matching and duplicate rules, and a rule that a new contact "
              f"needs an account (<a href=\"{REPO}salesforce\">the setup, deployable</a>). They catch duplicates inside "
              "Salesforce at the moment of saving. They can't see HubSpot, so they can't find a record missing from "
              "one side or a field the two systems disagree on.</p><p>The rules here are set to warn. In the browser "
              "a rep can save anyway. Through the API the same save is refused unless the caller sends "
              f"<code>allowSave</code> (<a href=\"{REPO}docs/proof/salesforce-rules.md\">proof</a>). Test a rule "
              "through the API before your integrations write through it.</p>"),
        _note("How I know it works",
              f"{s['planted']} problems planted, {s['found']} found, {len(s['decoys_flagged'])} look-alikes flagged.",
              f"<p>I loaded the same book into both systems and planted {s['planted']} problems across five types, "
              f"plus {s['decoys']} look-alikes that are fine. The run found {s['found']} of {s['planted']}, flagged "
              f"{len(s['false_flags'])} records that weren't planted, and {len(s['decoys_flagged'])} of the "
              f"look-alikes (<a href=\"{REPO}docs/proof/score.md\">score</a> · "
              f"<a href=\"{REPO}data/answer_key.json\">answer key</a>).</p><p>Each step is tested against stand-in "
              "HubSpot, Salesforce and Claude servers, so the rules hold without the live systems. That proves the "
              "steps do what they say. It doesn't predict what they'd find in a real org.</p>"),
        _note("What this doesn't cover", "Salesforce Leads, the native connector's settings, real-world mess.",
              "<p><b>Leads.</b> It models accounts, contacts and opportunities, not the Salesforce Lead object.</p>"
              "<p><b>The native connector.</b> It wasn't installed here. In a real org I'd start there: whether "
              "HubSpot contacts arrive as Leads or Contacts, which segment is allowed to sync, and the rule on each "
              f"field.</p><p><b>Real mess.</b> The data is synthetic, {total:,} records across both systems, and I "
              "planted the problems myself.</p>"),
        _note("Run it on your own exports", "Two CSV files, no keys, nothing written back.",
              "<p>Export companies, contacts and deals from both systems into one folder, then run:</p>"
              "<pre class=\"cmd\">python -m crm_reconcile diagnose-files ./exports</pre><p>You get the same "
              "findings as a report and a CSV. Nothing leaves your machine unless you turn on the Claude judge.</p>"),
    ])
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>HubSpot ↔ Salesforce: a diagnostic method</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500;600&family=IBM+Plex+Sans:wght@400;500;600;700&display=swap">
<style>{CSS}{SHEET_CSS}</style></head><body class="sheet">
<nav class="bar" aria-label="Sections"><a class="brand" href="#top"><i></i><b>CRM-RECONCILE</b>
<span>HubSpot ↔ Salesforce method sheet</span></a><span class="links"><a href="#checks">The 7 checks</a>
<a href="#checklist">Checklist</a><a href="#notes">Notes</a><a href="#findings">Findings</a></span>
<span class="meta"><a href="{REPO}docs/proof/score.md"><b>{s['found']}/{s['planted']}</b> planted found</a>
<a class="code" href="{code}">Code ↗</a></span></nav>
<main id="top">
<header class="hero"><div><h1>Where two CRMs disagree, and who fixes what.</h1>
<p class="lede">The seven checks my tool runs, in order, and a checklist to run the same checks on your own org.</p>
{mode}</div><div class="legend" aria-label="Legend"><p><span class="ring"></span>Runs on its own</p>
<p><span class="dash"></span>A person decides</p></div></header>

<section id="checks" aria-labelledby="checks-h"><div class="sec-head"><h2 id="checks-h">The seven checks</h2>
<p>Click a card for the rule, the why, the code and the test.</p></div>
<div class="method">{_method(fs, s, ownership, rec)}</div></section>

{_checklist()}

<section class="panel notes" id="notes" aria-label="Notes">{notes}</section>

<details id="findings"{" open" if local else ""}><summary>All {len(fs)} findings from the test run</summary>
<p class="hint">{len(issues)} problems, plus {s['links_proposed']} records that exist in both systems but aren't
paired by id yet. {rec['companies']} companies, {rec['contacts']} contacts and {rec['deals']} deals per system.</p>
{_findings_list(fs, rows)}</details>

<footer><span>No real company or person appears here. Run of {_e(findings['generated_at'][:10])}, judge model
<code>{_e(j['model'])}</code>.</span><a href="{code}">Code and tests ↗</a></footer>
</main>
<dialog id="drawer" aria-label="Step detail"><button class="close" aria-label="Close">×</button>
<div class="drawer-body"></div></dialog>
<script>{JS}</script></body></html>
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

SHEET_CSS = """
body.sheet{color-scheme:light;--bg:#F7F9FB;--surface:#fff;--line:#D5DEE8;--text:#15212F;--muted:#4B5A6B;
--accent:#1E4E8C;--accent-soft:#E8EFF8;--good:#1F7A4D;--good-soft:#E3F3EA;--warn:#A8332A;--warn-soft:#FBEAE8;
--ink:#15212F;--soft:#4B5A6B;--faint:#6B7A8C;--rule:#E3E9F0;--blue:#1E4E8C;--red:#C2362B;
--shadow:0 1px 2px rgba(21,33,47,.04),0 2px 8px rgba(21,33,47,.04);
--lift:0 4px 10px rgba(21,33,47,.06),0 14px 32px rgba(30,78,140,.14);
--mono:"IBM Plex Mono",ui-monospace,Menlo,monospace;--sans:"IBM Plex Sans",-apple-system,"Segoe UI",Roboto,sans-serif;
background:var(--bg) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='96' height='96'%3E%3Cpath d='M24 0V96M48 0V96M72 0V96M0 24H96M0 48H96M0 72H96' stroke='%231E4E8C' stroke-opacity='0.05'/%3E%3Cpath d='M0 0.5H96M0.5 0V96' stroke='%231E4E8C' stroke-opacity='0.11'/%3E%3C/svg%3E");
font:17px/1.65 var(--sans);color:var(--ink);scroll-padding-top:88px}
.sheet main{max-width:1328px;padding:56px 56px 64px}
.sheet section{margin-top:56px}
.sheet a{color:var(--blue);text-underline-offset:3px;text-decoration-color:rgba(30,78,140,.35)}
.sheet a:hover{text-decoration-color:var(--blue)}
.sheet code,.sheet pre{font-family:var(--mono);font-variant-ligatures:none}
.sheet code{background:var(--accent-soft);color:var(--ink);font-size:.82em;padding:1px 5px;border-radius:4px}
.small{font-size:15px;color:var(--soft);margin:0}
.bar{position:sticky;top:0;z-index:5;display:flex;align-items:center;justify-content:space-between;gap:24px;height:64px;
padding:0 56px;background:rgba(255,255,255,.92);backdrop-filter:blur(8px);border-bottom:1px solid var(--line)}
.bar a{text-decoration:none}.brand{display:flex;align-items:center;gap:12px}
.brand i{width:10px;height:10px;background:var(--blue)}.brand b{font:600 14px var(--mono);letter-spacing:.06em;color:var(--ink)}
.brand span{font-size:15px;color:var(--soft)}
.bar .links{display:flex;gap:28px}.bar .links a{font-size:15px;color:var(--soft)}.bar .links a:hover{color:var(--blue)}
.bar .meta{display:flex;gap:18px;font:13px var(--mono)}.bar .meta a{color:var(--soft)}
.bar .meta b{color:var(--ink);font-weight:600}.bar .meta .code{color:var(--blue);font-weight:600}
.hero{display:flex;justify-content:space-between;align-items:flex-end;gap:48px}
.hero h1{font:700 46px/1.22 var(--sans);letter-spacing:0;margin:0 0 16px;max-width:820px}
.hero .lede{font-size:19px;line-height:1.65;color:var(--soft);margin:0;max-width:820px}
.legend{flex-shrink:0;display:flex;flex-direction:column;gap:10px;padding-bottom:6px}
.legend p{margin:0;display:flex;align-items:center;gap:10px;font-size:16px}
.ring{width:18px;height:18px;border-radius:50%;border:1.5px solid var(--blue)}.dash{width:18px;height:2px;background:var(--red)}
.sec-head{display:flex;justify-content:space-between;align-items:baseline;gap:24px;margin-bottom:20px}
.sec-head h2{font:600 28px/1.3 var(--sans);margin:0}.sec-head p{margin:0;font-size:15px;color:var(--soft)}
.method{display:grid;grid-template-columns:repeat(4,1fr);gap:20px}
.sheet .mstep{position:relative;display:flex;flex-direction:column;gap:12px;min-height:270px;padding:24px;
background:var(--surface);border:1px solid var(--line);border-radius:12px;box-shadow:var(--shadow);
transition:border-color .15s,box-shadow .15s,transform .15s}
.sheet .mstep:hover,.sheet .mstep.on{border-color:var(--blue);box-shadow:var(--lift)}
.mstep .open{position:absolute;inset:0;background:none;border:0;cursor:pointer;z-index:1;border-radius:12px}
.mstep .open:focus-visible{outline:2px solid var(--blue);outline-offset:3px}
.mstep .tag{display:flex;align-items:center;gap:10px;margin:0;font:12px var(--mono);letter-spacing:.1em;
text-transform:uppercase;color:var(--soft)}
.sheet .mstep .n{width:30px;height:30px;border-radius:50%;border:1.5px solid var(--blue);background:none;
display:grid;place-items:center;font:600 14px var(--mono);color:var(--blue);letter-spacing:0}
.sheet .mstep h3{font:600 20px/1.4 var(--sans);margin:0}
.sheet .mstep .short{font-size:16px;line-height:1.6;color:var(--soft);margin:0;flex:1}
.metric{margin:0;border-top:1px dashed var(--line);padding-top:14px;font:13px var(--mono);color:var(--soft)}
.metric b{font:700 32px/1 var(--sans);color:var(--ink);margin-right:8px}#step-7 .metric b{color:var(--blue)}
.redline,.blueline{margin:0;font:13px/1.45 var(--mono);display:flex;gap:8px;align-items:baseline}
.redline{color:var(--red)}.blueline{color:var(--soft)}
.redline::before,.blueline::before{content:"";width:14px;height:2px;background:currentColor;flex-shrink:0;transform:translateY(-4px)}
.blueline::before{background:#8A9AAD}
.fcard{display:flex;flex-direction:column;gap:12px;min-height:270px;padding:24px;border:0;border-radius:12px;text-align:left;
background:var(--blue);color:#fff;box-shadow:var(--shadow);cursor:pointer;font:inherit;transition:box-shadow .15s}
.fcard:hover{box-shadow:var(--lift)}.fcard:focus-visible{outline:2px solid var(--blue);outline-offset:3px}
.fcard .k{font:12px var(--mono);letter-spacing:.1em;text-transform:uppercase;color:#C9D9EE}
.fcard .big{font:700 56px/1 var(--sans)}.fcard .txt{font-size:16px;line-height:1.6;color:#E4ECF7;flex:1}
.fcard .cta{font-weight:600}
.panel{background:var(--surface);border:1px solid var(--line);border-radius:14px;box-shadow:var(--shadow);overflow:hidden}
.panel summary{list-style:none;cursor:pointer;display:flex;gap:16px;align-items:center}
.panel summary::-webkit-details-marker{display:none}
.panel summary:focus-visible{outline:2px solid var(--blue);outline-offset:-2px}
.pm{width:18px;flex-shrink:0;text-align:center;font:500 22px/1 var(--mono);color:var(--blue)}
.pm::before{content:"+"}details[open]>summary .pm::before{content:"−"}
.checklist>details>summary{padding:22px 24px;border-bottom:1px solid var(--line)}
.checklist>details:not([open])>summary{border-bottom:0}
.sum{display:flex;flex-direction:column;gap:4px}.sum b{font:600 24px/1.35 var(--sans)}.sum>span{font-size:16px;color:var(--soft)}
.cols,.check{display:grid;grid-template-columns:20px 320px minmax(0,1fr) 250px 64px;gap:24px;align-items:start}
.cols{padding:10px 24px;border-bottom:1px solid var(--rule);font:11px var(--mono);letter-spacing:.1em;text-transform:uppercase;
color:var(--faint)}.cols span:last-child{text-align:right}
.sheet .check{padding:18px 24px;margin:0;border-bottom:1px solid var(--rule);font-size:inherit}
.check .box{width:18px;height:18px;border:1.5px solid #8A9AAD;border-radius:4px;margin-top:4px;cursor:pointer}
.check.done .box{background:var(--blue);border-color:var(--blue)}.check.done .what b{text-decoration:line-through}
.what{display:flex;flex-direction:column;gap:4px}.what b{font-size:17px;font-weight:600}
.what span{font-size:15px;line-height:1.6;color:var(--soft)}
.soql{display:flex;gap:12px;align-items:flex-start;background:#F1F4F8;padding:12px 14px;border-radius:8px}
.sheet .soql pre{flex:1;margin:0;padding:0;white-space:pre-wrap;overflow-wrap:anywhere;font-size:13px;line-height:1.6;
background:none;border-radius:0}
.sheet .copy{background:none;border:0;color:var(--blue);font:600 12px var(--mono);letter-spacing:.06em;
text-transform:uppercase;padding:0;flex-shrink:0}
.hs{margin:0;font-size:15px;line-height:1.6;color:var(--soft)}.hs .lbl{display:none}
.check .n{margin:0;text-align:right;font:700 22px/1.2 var(--sans)}
.checklist .small{padding:16px 24px}
.notes{padding:0 20px}
.note{border-bottom:1px solid var(--rule)}.note:last-child{border-bottom:0}
.note>summary{padding:18px 4px}.note>summary b{font-size:18px;font-weight:600;width:340px;flex-shrink:0}
.note>summary span:last-child{font-size:16px;color:var(--soft)}
.note-body{padding:0 4px 20px 38px;max-width:900px}.note-body p{margin:0 0 12px}.note-body p:last-child{margin:0}
.cmd{margin:0 0 12px;padding:10px 14px;background:#F1F4F8;border-radius:8px;font-size:14px;white-space:pre-wrap}
.sheet #findings{margin-top:56px;background:var(--surface);border:1px solid var(--line);border-radius:14px;
box-shadow:var(--shadow);padding:0 24px}
.sheet #findings>summary{padding:18px 0;font-size:18px}
.sheet .row{border-radius:8px}.sheet .chip{font-family:var(--sans)}
.sheet footer{display:flex;justify-content:space-between;gap:16px;margin-top:40px;font-size:14px;color:var(--soft)}
#drawer{position:fixed;inset:0 0 0 auto;margin:0;height:100%;max-height:none;width:min(760px,100%);padding:0;
background:var(--surface);color:var(--ink);border:0;border-radius:16px 0 0 16px;overflow-y:auto;
box-shadow:-24px 0 64px rgba(21,33,47,.18)}
.drawer-body{padding:40px 44px;min-height:100%}
#drawer::backdrop{background:rgba(21,33,47,.28)}
#drawer .close{position:absolute;top:28px;right:28px;width:40px;height:40px;border-radius:50%;border:1px solid var(--line);
background:var(--surface);color:var(--soft);font:400 26px/1 var(--sans);display:grid;place-items:center;padding:0 0 3px}
#drawer .close:hover{color:var(--ink);border-color:var(--soft)}
#drawer .close:focus-visible{outline:2px solid var(--blue);outline-offset:2px}
#drawer .kicker{font:12px var(--mono);letter-spacing:.1em;text-transform:uppercase;color:var(--blue);margin:0 0 10px}
#drawer h2{font:700 32px/1.25 var(--sans);margin:0 0 24px;padding-right:56px}
#drawer dl{display:grid;grid-template-columns:110px 1fr;gap:16px 18px;margin:0 0 32px}
#drawer dt{font:12px var(--mono);letter-spacing:.1em;text-transform:uppercase;color:var(--faint);padding-top:4px}
#drawer dd{margin:0;font-size:17px;line-height:1.65}
#drawer .own-t{border-radius:10px;font-size:14px}#drawer .own-t th{font:11px var(--mono);letter-spacing:.08em;text-transform:uppercase}
#drawer .small{margin:12px 0 32px}
#drawer .links{font:14px var(--mono);margin:0 0 8px}#drawer .tests{margin:0 0 28px;padding:0;list-style:none}
#drawer .tests li{font:13px var(--mono);overflow-wrap:anywhere;margin-bottom:6px}
#drawer .tests li::before{content:"✓  ";color:var(--good)}#drawer .tests a{color:var(--soft)}
.gos{display:flex;flex-wrap:wrap;gap:10px}
.go{background:var(--blue);color:#fff;border:0;border-radius:8px;font:600 15px var(--sans);padding:11px 16px;cursor:pointer}
@media (max-width:1180px){.method{grid-template-columns:repeat(2,1fr)}.bar .links{display:none}
.cols{display:none}.check{grid-template-columns:20px minmax(0,1fr) 56px;gap:8px 16px}
.check .soql,.check .hs{grid-column:2/3}.check .n{grid-column:3;grid-row:1}
.hs .lbl{display:inline;font:11px var(--mono);letter-spacing:.1em;text-transform:uppercase;color:var(--faint);margin-right:8px}
.note>summary{flex-wrap:wrap}.note>summary b{width:auto}.note>summary span:last-child{flex-basis:100%;padding-left:34px}}
@media (max-width:720px){.sheet main{padding:32px 18px 48px}.bar{padding:0 18px}.brand span,.bar .meta>a:first-child{display:none}
.hero{flex-direction:column;align-items:flex-start}.hero h1{font-size:34px}.sec-head{flex-direction:column}
.method{grid-template-columns:1fr}.sheet .mstep,.fcard{min-height:0}.drawer-body{padding:28px 22px}
#drawer{border-radius:0}#drawer dl{grid-template-columns:1fr;gap:6px}.sheet footer{flex-direction:column}}
@media (prefers-reduced-motion:reduce){.sheet .mstep,.fcard{transition:none}}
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
    try { await navigator.clipboard.writeText(b.parentElement.querySelector('pre').textContent); b.textContent = 'Copied'; }
    catch (e) { b.textContent = 'Select and copy'; }
    setTimeout(() => b.textContent = b.dataset.label || 'Copy', 1500);
  }));
  document.querySelectorAll('.check .box').forEach(x => x.addEventListener('click', () =>
    x.closest('.check').classList.toggle('done')));
  const drawer = document.getElementById('drawer');
  if (drawer) {
    let card = null;
    const shut = () => drawer.open && drawer.close();
    drawer.addEventListener('close', () => { if (card) { card.classList.remove('on'); card.querySelector('.open').focus(); } });
    drawer.querySelector('.close').addEventListener('click', shut);
    drawer.addEventListener('click', e => { if (e.target === drawer) shut(); });
    document.querySelectorAll('.mstep .open').forEach(b => b.addEventListener('click', () => {
      card = b.closest('.mstep'); card.classList.add('on');
      drawer.querySelector('.drawer-body').innerHTML = card.querySelector('.detail').innerHTML;
      drawer.showModal(); drawer.scrollTop = 0;
    }));
    document.addEventListener('click', e => {
      const go = e.target.closest('[data-go]'); if (!go) return;
      if (drawer.open) { card = null; shut(); }
      const all = document.getElementById('findings'); all.open = true;
      document.querySelector(`[data-filter-type="${go.dataset.go}"]`)?.click();
      all.scrollIntoView({behavior: 'smooth'});
    });
  }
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
