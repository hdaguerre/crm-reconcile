"""The dashboard: one static page built from a diagnosis and its score.

`render` builds the page: the public, read-only snapshot, or (local=True) the local page, where each fix a person
may approve gets an Approve button that posts to `serve`, a server on 127.0.0.1 that writes the fix through the
same adapters as `apply` (compare-and-set included). The approve token is never in the page: the operator gets it
in the URL #fragment printed to the terminal, which the browser keeps to itself.
"""
import hmac
import json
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


def _row(f: dict, ownership: dict, matches: dict, local: bool) -> str:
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
                  else "<span class=\"muted\">Approve runs on a local copy with the system keys, not on this "
                       "public page.</span>")
    else:
        action = "<span class=\"muted\">Left to a person: the engine never applies this kind of fix.</span>"
    reason = "" if f.get("fuzzy") or f["type"] == "field_conflict" else f"<p>{_e(f['reason'])}</p>"  # the fix says it
    return f"""<details class="row" id="{_e(f['id'])}" data-type="{_e(f['type'])}" data-system="{_e(f['system'])}"
 data-actor="{actor}" data-fuzzy="{'1' if f.get('fuzzy') else '0'}">
<summary><span class="mono muted">{_e(f['id'])}</span><span class="badge">{TYPE_LABEL[f['type']]}</span>
<span class="name">{_title(f)}</span><span class="where">{OBJECT_LABEL[f['object']]} · {SYSTEM_LABEL[f['system']]}</span>
<span class="act {actor}">{'Fix ready' if actor == 'approve' else 'Person decides'}</span></summary>
<div class="body">{reason}{judge}{_records(f)}
<p class="fix"><b>Fix:</b> {_fix_text(f, ownership)}</p>
<div class="foot">{planted}<span class="grow"></span>{action}</div></div></details>"""


def _bars(s: dict, findings: list) -> str:
    top = max(v["planted"] for v in s["per_type"].values()) or 1
    out = []
    for t in ISSUE_TYPES:
        v = s["per_type"][t]
        split = {k: sum(1 for f in findings if f["type"] == t and f["system"] == k)
                 for k in ("hubspot", "salesforce", "both")}
        tip = " · ".join(f"{SYSTEM_LABEL[k]} {n}" for k, n in split.items() if n)
        out.append(f"""<button class="bar" data-filter-type="{t}" data-tip="{_e(tip)}"
 aria-label="{TYPE_LABEL[t]}: {v['found']} of {v['planted']} planted found ({_e(tip)})">
<span class="bl">{TYPE_LABEL[t]}</span><span class="track"><span class="fill" style="width:{100 * v['found'] / top:.1f}%"></span></span>
<span class="bv"><b>{v['found']}</b> of {v['planted']}</span></button>""")
    return "".join(out)


def render(findings: dict, s: dict, ownership: dict, local: bool = False) -> str:
    fs = findings["findings"]
    j = s["judge"]
    rec = findings["records"]["hubspot"]
    issues = [f for f in fs if f["type"] in ISSUE_TYPES]
    fuzzy = [f for f in fs if f.get("fuzzy")]
    approvable = [f for f in fs if _actor(f) == "approve"]
    person = [f for f in fs if _actor(f) == "person"]
    kinds = {k: sum(1 for f in approvable if f["fix"]["kind"] == k) for k in ("update", "link", "set_company")}
    pct = round(100 * s["found"] / s["planted"]) if s["planted"] else 0
    rows = "".join(_row(f, ownership, s["matches"], local) for f in fs)
    own_rows = "".join(
        f"<tr><td>{OBJECT_LABEL[o]}</td><td>{FIELD_LABEL.get(fld, fld)}</td><td><b>{SYSTEM_LABEL[r['owner']]}</b>"
        f"</td><td>{_e(r['why'])}</td></tr>"
        for o in ("companies", "contacts", "deals") for fld, r in ownership[o].items())
    chips = "".join(f'<button class="chip" data-filter-type="{t}">{TYPE_LABEL[t]} <i>{sum(f["type"] == t for f in fs)}</i>'
                    f"</button>" for t in ISSUE_TYPES)
    mode = ("<p class=\"mode local\">Local mode: Approve writes to the live systems through the same checks as "
            "<code>apply</code>.</p>" if local else "")
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>CRM reconcile · HubSpot ↔ Salesforce diagnostic</title>
<style>{CSS}</style></head><body><main>
<header>
<p class="eyebrow">CRM hygiene diagnostic · HubSpot ↔ Salesforce · run {_e(findings['generated_at'][:10])}</p>
<h1>{s['found']} of {s['planted']} planted problems found. Nothing else flagged.</h1>
<p class="lede">Two CRMs hold the same synthetic book: {rec['companies']} companies, {rec['contacts']} contacts and
{rec['deals']} deals in each. {s['planted']} problems were planted on purpose, plus {s['decoys']} look-alikes that
are fine and must not be flagged. Code reads both systems and decides every exact match. Claude is asked only about
the {j['pairs']} company pairs code can't settle. Every write waits for a person.</p>{mode}
<div class="tiles">
<div class="tile"><span>Planted problems found</span><b>{s['found']}<small> of {s['planted']}</small></b><em>{pct}% recall</em></div>
<div class="tile"><span>False flags</span><b>{len(s['false_flags'])}</b><em>{len(s['decoys_flagged'])} of {s['decoys']} look-alikes flagged</em></div>
<div class="tile"><span>Claude cost per run</span><b>${j['cold']['cost']:.4f}</b><em>{j['pairs']} calls · {j['cold']['input_tokens'] + j['cold']['output_tokens']:,} tokens · a rerun from cache costs $0</em></div>
<div class="tile"><span>Fixes ready to approve</span><b>{len(approvable)}</b><em>{kinds['update']} field fixes · {kinds['link']} links · {kinds['set_company']} company links</em></div>
</div></header>

<section><h2>Who does what</h2>
<div class="flow">
<button class="step" data-filter-actor="code"><span class="n">1</span><b>Code decides</b>
<span>{len(fs) - len(fuzzy)} findings from exact rules: same domain or email, the HubSpot id, field values, dates.</span></button>
<button class="step" data-filter-fuzzy="1"><span class="n">2</span><b>Claude judges</b>
<span>{len(fuzzy)} company pairs with no domain and close names. {s['fuzzy']['found']} of {s['fuzzy']['planted']} right,
{s['review']} sent to a person for low confidence.</span></button>
<button class="step" data-filter-actor="approve"><span class="n">3</span><b>A person approves</b>
<span>{len(approvable)} one-click fixes, checked against the live value before writing. {len(person)} stay a
person's call: merges, creates, stale deals.</span></button>
</div></section>

<section><h2>Planted problems, by type</h2>
<p class="hint">Bar length = found. Click a bar to list its findings.</p>
<div class="bars">{_bars(s, fs)}</div>
<p class="hint">Plus {s['links_proposed']} records that exist in both systems but aren't paired by id yet: each gets a
link fix.</p></section>

<section id="findings"><h2>Findings</h2>
<div class="filters" role="toolbar" aria-label="Filter findings">
<button class="chip on" data-filter-type="issues">All planted-type issues <i>{len(issues)}</i></button>{chips}
<button class="chip" data-filter-type="unlinked">Not linked yet <i>{s['links_proposed']}</i></button>
<button class="chip" data-filter-type="all">Everything <i>{len(fs)}</i></button>
<select id="sys" aria-label="System"><option value="">Any system</option><option value="hubspot">HubSpot</option>
<option value="salesforce">Salesforce</option><option value="both">Both</option></select>
<input id="q" type="search" placeholder="Search a name" aria-label="Search a name">
</div>
<p class="count" aria-live="polite"><span id="shown"></span> shown <button id="reset" class="link">Clear filters</button></p>
<div id="list">{rows}</div></section>

<section><h2>Field ownership</h2>
<p class="hint">When both systems hold a field and disagree, the owner's value wins. Written down once, enforced by
the engine. Lifecycle stage stays HubSpot-only.</p>
<table class="own-t"><thead><tr><th>Object</th><th>Field</th><th>Owner</th><th>Why</th></tr></thead>
<tbody>{own_rows}</tbody></table></section>

<footer>Synthetic test data in a HubSpot portal and a Salesforce Developer org; no real company or person.
Snapshot of batch <code>{_e(findings['batch'])}</code>. Judge model <code>{_e(j['model'])}</code>.</footer>
<div id="tip" role="tooltip" hidden></div>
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
main{max-width:1080px;margin:0 auto;padding:36px 20px 64px}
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
.tiles{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}
.tile{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.tile span{display:block;font-size:13px;color:var(--muted)}
.tile b{display:block;font-size:34px;line-height:1.15;font-variant-numeric:tabular-nums;margin:4px 0}
.tile b small{font-size:16px;color:var(--muted);font-weight:500}
.tile em{font-style:normal;font-size:12px;color:var(--muted)}
.flow{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}
.step{text-align:left;background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:14px 16px;
display:grid;grid-template-columns:28px 1fr;gap:2px 10px;transition:border-color .15s,box-shadow .15s}
.step:hover,.step:focus-visible,.step.on{border-color:var(--accent);box-shadow:0 2px 10px rgba(37,125,224,.12)}
.step .n{grid-row:span 2;width:26px;height:26px;border-radius:50%;background:var(--accent-soft);color:var(--accent);
display:grid;place-items:center;font-weight:700;font-size:13px}
.step span:not(.n){font-size:13px;color:var(--muted)}
.hint{font-size:13px;color:var(--muted);margin:0 0 10px}
.bars{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:10px 12px;margin-bottom:8px}
.bar{display:grid;grid-template-columns:200px 1fr 90px;align-items:center;gap:12px;width:100%;background:none;
border:0;border-radius:6px;padding:7px 6px;text-align:left}
.bar:hover,.bar:focus-visible,.bar.on{background:var(--accent-soft)}
.bl{font-size:14px}.bv{font-size:13px;color:var(--muted);font-variant-numeric:tabular-nums}.bv b{color:var(--text)}
.track{height:14px;display:block}
.fill{display:block;height:14px;background:var(--accent);border-radius:0 4px 4px 0;min-width:2px}
.filters{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.chip{border:1px solid var(--line);background:var(--surface);border-radius:999px;padding:5px 12px;font-size:13px}
.chip i{font-style:normal;color:var(--muted);margin-left:4px;font-variant-numeric:tabular-nums}
.chip:hover{border-color:var(--accent)}.chip.on{background:var(--accent);border-color:var(--accent);color:#fff}
.chip.on i{color:#dbe9fb}
select,input[type=search]{font:inherit;font-size:13px;border:1px solid var(--line);background:var(--surface);
color:var(--text);border-radius:8px;padding:5px 10px}
input[type=search]{min-width:180px}
.count{font-size:13px;color:var(--muted);margin:10px 0}
.link{background:none;border:0;color:var(--accent);padding:0 0 0 8px;font-size:13px}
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
#tip{position:fixed;z-index:10;background:var(--text);color:var(--bg);font-size:12px;padding:5px 8px;border-radius:6px;
pointer-events:none}
@media (max-width:820px){.tiles{grid-template-columns:repeat(2,1fr)}.flow{grid-template-columns:1fr}
.row>summary{grid-template-columns:44px 1fr;}.row>summary .where,.row>summary .act{display:none}
.bar{grid-template-columns:140px 1fr 70px}}
"""

JS = """
(() => {
  const rows = [...document.querySelectorAll('#list .row')];
  const state = {type: 'issues', actor: '', fuzzy: '', system: '', q: ''};
  const ISSUES = ['duplicate','one_system_only','field_conflict','orphan_contact','stale'];
  const shown = document.getElementById('shown');
  function apply() {
    let n = 0;
    for (const r of rows) {
      const d = r.dataset;
      const ok = (state.type === 'all' || (state.type === 'issues' ? ISSUES.includes(d.type) : d.type === state.type))
        && (!state.system || d.system === state.system)
        && (!state.fuzzy || d.fuzzy === state.fuzzy)
        && (!state.actor || (state.actor === 'code' ? d.fuzzy === '0' : d.actor === state.actor))
        && (!state.q || r.querySelector('.name').textContent.toLowerCase().includes(state.q));
      r.hidden = !ok; n += ok;
    }
    shown.textContent = n;
    document.querySelectorAll('[data-filter-type]').forEach(b =>
      b.classList.toggle('on', b.dataset.filterType === state.type && !b.classList.contains('step')));
    document.querySelectorAll('.step').forEach(b => b.classList.toggle('on',
      Boolean((b.dataset.filterActor && b.dataset.filterActor === state.actor) || (b.dataset.filterFuzzy && state.fuzzy))));
  }
  const go = () => document.getElementById('findings').scrollIntoView({behavior: 'smooth'});
  document.querySelectorAll('[data-filter-type]').forEach(b => b.addEventListener('click', () => {
    state.type = b.dataset.filterType; state.actor = ''; state.fuzzy = ''; apply();
    if (b.classList.contains('bar')) go();
  }));
  document.querySelectorAll('.step').forEach(b => b.addEventListener('click', () => {
    state.type = 'all'; state.actor = b.dataset.filterActor || ''; state.fuzzy = b.dataset.filterFuzzy || '';
    apply(); go();
  }));
  document.getElementById('sys').addEventListener('change', e => { state.system = e.target.value; apply(); });
  document.getElementById('q').addEventListener('input', e => { state.q = e.target.value.trim().toLowerCase(); apply(); });
  document.getElementById('reset').addEventListener('click', () => {
    Object.assign(state, {type: 'issues', actor: '', fuzzy: '', system: '', q: ''});
    document.getElementById('sys').value = ''; document.getElementById('q').value = ''; apply();
  });
  const tip = document.getElementById('tip');
  document.querySelectorAll('.bar').forEach(b => {
    const show = e => { tip.textContent = b.dataset.tip; tip.hidden = false;
      const r = b.querySelector('.fill').getBoundingClientRect();
      tip.style.left = (e && e.clientX ? e.clientX + 12 : r.right + 8) + 'px';
      tip.style.top = (e && e.clientY ? e.clientY - 30 : r.top - 4) + 'px'; };
    b.addEventListener('mousemove', show); b.addEventListener('focus', () => show());
    b.addEventListener('mouseleave', () => tip.hidden = true); b.addEventListener('blur', () => tip.hidden = true);
  });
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
