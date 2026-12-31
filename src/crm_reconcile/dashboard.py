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
from typing import Callable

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
    """Who acts next: a one-click approval, or a person's own call."""
    return "approve" if f["fix"] and f["fix"]["kind"] in APPROVABLE else "person"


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


def render(findings: dict, s: dict, ownership: dict, local: bool = False) -> str:
    fs = findings["findings"]
    j = s["judge"]
    rec = findings["records"]["hubspot"]
    total = sum(sum(r.values()) for r in findings["records"].values())
    issues = [f for f in fs if f["type"] in ISSUE_TYPES]
    approvable = [f for f in fs if _actor(f) == "approve"]
    rows = "".join(_row(f, ownership, s["matches"], local) for f in fs)
    fields = [(o, fld, r) for o in ("companies", "contacts", "deals") for fld, r in ownership[o].items()]
    hubspot_owned = sum(r["owner"] == "hubspot" for _, _, r in fields)
    own_rows = "".join(
        f"<tr><td>{OBJECT_LABEL[o]}</td><td>{FIELD_LABEL.get(fld, fld)}</td><td><b>{SYSTEM_LABEL[r['owner']]}</b>"
        f"</td><td>{_e(r['why'])}</td><td>{SYNC_RULE[r['owner']]}</td></tr>" for o, fld, r in fields)
    checks = "".join(f"<div class=\"check\"><b>{label}</b><button class=\"copy\">Copy</button>"
                     f"<pre>{_e(soql)}</pre></div>" for label, soql in ORG_CHECKS)
    mode = ("<p class=\"mode local\">Local mode: Approve writes to the live systems through the same checks as "
            "<code>apply</code>.</p>" if local else "")
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>HubSpot ↔ Salesforce: a worked diagnostic</title>
<style>{CSS}</style></head><body><main>
<header>
<p class="eyebrow">Worked diagnostic · HubSpot ↔ Salesforce · synthetic data</p>
<h1>Marketing and sales are working from two different customer lists.</h1>
<p class="lede">The scenario: a Series B SaaS company runs marketing on HubSpot and sales on Salesforce, and the sync
has drifted. Forecast, routing and reports now depend on which system you open. This is what I'd look for, what I'd
fix, and what I'd leave to a person.</p>{mode}</header>

<section><h2>What was wrong</h2>
<div class="problems">{"".join(_problem(t, fs) for t in ISSUE_TYPES)}</div></section>

<section><h2>Three calls</h2>
<ol class="calls">
<li><b>Give every shared field one owner.</b> Salesforce owns deals and account data. HubSpot owns contact names,
titles and phones. When they disagree, the owner wins and nobody debates it record by record.</li>
<li><b>Automate what can be undone.</b> Code settles exact matches. Claude judged only the {j['pairs']} company pairs
code couldn't settle. {len(approvable)} fixes wait for a one-click approval; merges, new records and stale deals stay
with a person.</li>
<li><b>Configure before you build.</b> The native sync can enforce every field Salesforce owns. It has no rule where
HubSpot always wins, so the {hubspot_owned} HubSpot-owned fields need a check outside it. That gap is the case for
building something, and it's a small one.</li>
</ol></section>

<section><h2>Use this on your own CRM</h2>
<details class="take"><summary>Four checks to run on any Salesforce org <span>read-only, a few minutes</span></summary>
<p>Paste each into the Developer Console's Query Editor. Any rows returned are records to look at.</p>{checks}</details>
<details class="take"><summary>A field ownership table, with the sync rule for each <span>{len(fields)} fields to argue about once</span></summary>
<p>Change the owners to fit the client. “Always use Salesforce” copies deletions into HubSpot too, so check for blanks
before switching it on. “Two-way” means the latest edit wins, whoever made it.</p>
<div class="scroll"><table class="own-t"><thead><tr><th>Object</th><th>Field</th><th>Owner</th><th>Why</th><th>Native sync rule</th></tr></thead>
<tbody>{own_rows}</tbody></table></div></details>
<details class="take"><summary>Test a duplicate rule on a company that isn't one <span>before it stops an integration</span></summary>
<p>I set a Salesforce duplicate rule to warn on similar account names or the same website. In the browser a rep sees
the warning and can save anyway. Through the API there's no warning: the save is refused unless the caller tells
Salesforce to save regardless. The rule caught the real duplicates. It also refused “Quilova Security Advisors”, a
different company with its own website, because the name was close to an existing account.</p>
<p>Before turning on a rule with fuzzy name matching, save a legitimate company with a similar name through the API,
the way your integrations write. If it's refused, take name matching out of that rule, or have the integration save
anyway and send the match to a person.</p></details>
</section>

<section class="limits"><h2>What this doesn't cover</h2>
<ul><li><b>Leads.</b> It models accounts, contacts and opportunities, not the Salesforce Lead object.</li>
<li><b>The native connector.</b> It wasn't installed here. In a real org I'd start there: whether HubSpot contacts
arrive as Leads or Contacts, which segment is allowed to sync, and the rule on each field.</li>
<li><b>Real mess.</b> The data is synthetic, {total:,} records across both systems, and I planted the problems myself.</li></ul>
<p class="proof"><b>Does it work?</b> It found {s['found']} of {s['planted']} planted problems with
{len(s['false_flags'])} false flags, for ${j['cold']['cost']:.4f} in Claude calls. That proves the checks run
correctly. It doesn't predict the hit rate on a real org.</p></section>

<details id="findings"{" open" if local else ""}><summary>Show all {len(fs)} findings</summary>
<p class="hint">{len(issues)} problems, plus {s['links_proposed']} records that exist in both systems but aren't
paired by id yet. {rec['companies']} companies, {rec['contacts']} contacts and {rec['deals']} deals per system.</p>
{_findings_list(fs, rows)}</details>

<footer>No real company or person appears here. Run of {_e(findings['generated_at'][:10])}, judge model
<code>{_e(j['model'])}</code>.</footer>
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
            length = int(self.headers.get("Content-Length") or 0)
            if length > 10_000:
                return self._send(413, {"error": "too large"})
            try:
                fid = json.loads(self.rfile.read(length) or b"{}").get("id")
            except (ValueError, AttributeError):
                return self._send(400, {"error": "send {\"id\": \"F001\"}"})
            f = by_id.get(fid)
            if not f:
                return self._send(404, {"error": f"no finding {fid!r}"})
            if not f["fix"] or f["fix"]["kind"] not in APPROVABLE:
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
#findings{margin-top:36px}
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
