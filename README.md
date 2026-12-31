# crm-reconcile

Finds where HubSpot and Salesforce disagree about the same companies, contacts and deals, and says who should fix
each one. It reads both systems, compares them, and writes a list of findings. Each finding names the records,
proposes a fix, and says whether that fix is safe to apply or needs a person to decide.

The method, step by step: **https://crm-reconcile.hdaguerre.workers.dev**

[![The method page: the seven checks, what each one found, and which ones wait for a person](docs/screenshots/method.png)](https://crm-reconcile.hdaguerre.workers.dev)

## Try it in two minutes, no keys

The repo ships with CSV exports of a small test org. Running the tool on them needs no keys and sends nothing
over the network:

```sh
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m crm_reconcile diagnose-files examples/exports --today 2026-12-31
```

```
36 findings, 4 pairs for a person -> <repo>/out/files/report.html and findings.csv
```

Open `out/files/report.html`. `findings.csv` holds the same list, one row per finding, ready for a spreadsheet.

![The report from the two-minute run: each problem with a before and after, and the pairs a person has to check](docs/screenshots/report.png)

## Run it on your own exports

Export these six files and put them in two folders:

| Folder | Files |
|---|---|
| `hubspot/` | `companies.csv`, `contacts.csv`, `deals.csv` |
| `salesforce/` | `accounts.csv`, `contacts.csv`, `opportunities.csv` |

```sh
.venv/bin/python -m crm_reconcile diagnose-files path/to/exports --dates mdy
```

- **Column names:** `exports.json` lists the headers it accepts for each field. Case, spaces and punctuation are
  ignored. If your export names a column differently, add the name there.
- **Deal stages:** `exports.json` also sorts every stage label into one of six buckets so the two pipelines can be
  compared. Add your custom stages.
- **Field owners:** `ownership.json` says which system owns each field. When the two systems disagree, the owner's
  value is the one to keep. Change it to match how your team works.
- **Near-duplicate names:** by default, company pairs with close names and no website go to a person. Add `--judge`
  to send them to Claude instead. That needs `OPENROUTER_API_KEY`, and the two records leave your machine.
- **Missing HubSpot id:** if your Salesforce exports have no HubSpot id column, the "not linked" check is skipped, and
  the report says so.

## What it checks

| # | Step | Rule |
|---|---|---|
| 1 | Read | Reads only records carrying one batch tag. Writes nothing. |
| 2 | Exact duplicates | Two records share a domain, an email, or a name at the same company. A person picks the record to keep. |
| 3 | Near-duplicates | Companies with no website whose names are at least 85% alike go to Claude. If Claude is less than 0.80 sure, the pair goes to a person. Claude sees the records but never their ids. |
| 4 | Pair across systems | Records are paired by HubSpot id first, then by domain or email. A record with no match on the other side goes to a person. |
| 5 | Compare fields | Each shared field has one owner (`ownership.json`), and the owner's value wins. A blank value never overwrites a filled one. |
| 6 | Orphans and stale deals | A contact with no company gets the company the other system knows about. An open deal past its close date goes to its owner. |
| 7 | Write | Applies only fixes a person approved. It re-reads each value first and skips the fix if the value changed since the diagnosis, so a second run writes nothing. |

The page linked above shows each step with its rule, the reason for it, the result on the test run, and links to
the code and tests.

## What it never does

- It never deletes a record.
- It never merges or creates a record, and never closes a stale deal. Those findings go to a person.
- It never writes outside the tagged batch.
- It never applies a fix that would blank a field unless a person approves that fix by its id.
- It never overwrites a value that changed after the diagnosis. That fix is skipped and reported.

## Full run against live systems

This is how the test org was built and measured. You need a HubSpot account, a Salesforce org (Developer Edition or
a sandbox), and an OpenRouter key for the near-duplicate check.

**1. Salesforce.** Deploy the custom fields, the matching and duplicate rules, the validation rule and the permission
set from `salesforce/`. `salesforce/README.md` covers the deploy and the two pieces you set up by hand: the OAuth
app and the integration user.

**2. HubSpot.** Create a private app with these scopes:
- read and write on companies, contacts and deals
- schema write on the same three objects, so `seed` can create its properties

**3. Keys.** Put them in `.env`, which git ignores:

```
HUBSPOT_TOKEN=
SF_DOMAIN=            # yourorg.my.salesforce.com
SF_CLIENT_ID=
SF_CLIENT_SECRET=
OPENROUTER_API_KEY=
JUDGE_MODEL=          # optional; default anthropic/claude-opus-5.6
```

**4. Run:**

| Command | What it does |
|---|---|
| `seed` | Generates test data with 40 known problems and 8 decoys, and loads it into both systems under one batch tag. The answer key goes to `data/answer_key.json`. |
| `prove-rules` | Tries saves the Salesforce rules should block, and logs what the org answered in `docs/proof/salesforce-rules.md`. |
| `diagnose` | Reads both systems and writes `out/findings.json`. Every finding has an id. |
| `score` | Checks the findings against the answer key and writes `docs/proof/score.md`. |
| `dashboard` | Builds the public read-only page, `site/index.html`. With `--serve`, it serves the page on 127.0.0.1 with working Approve buttons. |
| `apply F03 F07` | Writes the fixes with those ids. `apply --safe` writes every field fix and link that doesn't blank a value. |

Run each as `.venv/bin/python -m crm_reconcile <command>`. Add `--help` to any command for its options.

## Proof

[![Page 1 of the diagnostic readout: what's broken, root cause, and how the result was checked](docs/screenshots/readout.png)](docs/readout/readout.pdf)

The readout (`docs/readout/readout.pdf`, two pages) and the decision record (`docs/readout/decision-record.pdf`, one
page) are written for the person who owns the CRMs, not for an engineer.

- `docs/proof/score.md`: 40 of 40 planted problems found, no false flags, 0 of 8 decoys flagged. The four
  near-duplicates sent to Claude cost $0.01.
- `docs/proof/salesforce-rules.md`: what the org answered when the tool tried saves its rules should block.
- `docs/proof/org-checks.md`: eight read-only queries you can run on your own Salesforce org, with the counts they
  returned on the test org.

## Limits

- **Synthetic data.** The test data is generated: real orgs have more varied mess than any generator plants.
- **Leads.** Leads are not checked, only companies, contacts and deals.
- **The connector.** The connector's own sync settings and error log are not checked either.
- **Companies with no website.** They can't be matched across systems by domain, so one may show up as "missing"
  on the other side when it is there under another name.
- **Permission set.** It grants more than the engine uses. `salesforce/README.md` lists the fields a production
  setup should limit it to.

## Layout

```
src/crm_reconcile/   engine.py (the diagnosis, no I/O), hubspot.py, salesforce.py, files.py (CSV mode),
                     judge.py (Claude via OpenRouter), score.py, seed.py, rule_proof.py, dashboard.py
tests/               pytest, against local HTTP fakes of both APIs; no keys needed
salesforce/          the org setup as metadata
examples/exports/    the test org as CSV exports
docs/proof/          run logs
```

```sh
.venv/bin/pytest -q
```
