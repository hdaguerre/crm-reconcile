"""Command line: `seed` loads the test data, `prove-rules` tests the Salesforce rules, `diagnose` writes the findings,
`diagnose-files` reports on CSV exports without touching either system,
`apply` writes the fixes a person approved, `score` measures the findings against the answer key, `dashboard` builds the page (and serves it locally)."""
import argparse
import json
import os
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

from .http import Http
from .hubspot import API as HUBSPOT_API, HubSpot
from . import rule_proof
from .engine import Snapshot, diagnose as run_diagnosis
from .files import ExportError, read_exports
from .judge import MODEL, Judge
from . import dashboard as board, score as scoring
from .salesforce import Salesforce
from .seed import generate

ROOT = Path(__file__).resolve().parents[2]
ANSWER_KEY = ROOT / "data" / "answer_key.json"
FINDINGS = ROOT / "out" / "findings.json"
SAFE_KINDS = {"update", "link"}  # what `apply --safe` writes; merges, creates and stale deals are never applied


def _env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"{name} is not set: add it to .env")
    return value


def seed(args) -> None:
    if ANSWER_KEY.exists():  # reruns reuse the first run's parameters, so they regenerate identical data
        saved = json.loads(ANSWER_KEY.read_text())
        params = {"seed": saved["seed"], "today": saved["today"], "batch": saved["batch"]}
    else:
        params = {"seed": args.seed, "today": args.today or date.today().isoformat(), "batch": args.batch}
    ds = generate(seed=params["seed"], today=date.fromisoformat(params["today"]))
    ANSWER_KEY.parent.mkdir(exist_ok=True)
    ANSWER_KEY.write_text(json.dumps(params | {"issues": ds.answer_key, "decoys": ds.decoys}, indent=1) + "\n")
    print(f"seed={params['seed']} today={params['today']} batch={params['batch']}: "
          f"{len(ds.answer_key)} issues, {len(ds.decoys)} decoys -> {ANSWER_KEY.relative_to(ROOT)}")
    if args.dry_run:
        return

    mapping = json.loads((ROOT / "mapping.json").read_text())
    hs = HubSpot(Http(HUBSPOT_API, {"Authorization": f"Bearer {_env('HUBSPOT_TOKEN')}"}), mapping)
    print("HubSpot properties created:", hs.ensure_schema() or "none")
    hs_ids = hs.load(ds.hubspot, batch=params["batch"])
    print("HubSpot:", {o: len(v) for o, v in hs_ids.items()})
    sf = Salesforce.connect(_env("SF_DOMAIN"), _env("SF_CLIENT_ID"), _env("SF_CLIENT_SECRET"), mapping)
    sf_ids = sf.load(ds.salesforce, batch=params["batch"], hubspot_ids=hs_ids, linked=ds.linked)
    print("Salesforce:", {o: len(v) for o, v in sf_ids.items()})


def prove_rules(args) -> None:
    if not ANSWER_KEY.exists():
        raise SystemExit("no data/answer_key.json: run `seed` first")
    from datetime import datetime, timezone
    sf = Salesforce.connect(_env("SF_DOMAIN"), _env("SF_CLIENT_ID"), _env("SF_CLIENT_SECRET"), {})
    results = rule_proof.run(sf.http, rule_proof.attempts_for(sf.http, json.loads(ANSWER_KEY.read_text())))
    out = ROOT / "docs" / "proof" / "salesforce-rules.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(rule_proof.report(results, when=datetime.now(timezone.utc).isoformat(timespec="seconds")))
    print(out.read_text())
    if any(r["as_expected"] is False for r in results):
        raise SystemExit("a rule did not behave as expected: see the table")


def _systems() -> tuple[HubSpot, Salesforce]:
    mapping = json.loads((ROOT / "mapping.json").read_text())
    hs = HubSpot(Http(HUBSPOT_API, {"Authorization": f"Bearer {_env('HUBSPOT_TOKEN')}"}), mapping)
    return hs, Salesforce.connect(_env("SF_DOMAIN"), _env("SF_CLIENT_ID"), _env("SF_CLIENT_SECRET"), mapping)


def diagnose(args) -> None:
    batch = args.batch or (json.loads(ANSWER_KEY.read_text())["batch"] if ANSWER_KEY.exists() else None)
    if not batch:
        raise SystemExit("no batch: pass --batch or run `seed` first")
    today = date.fromisoformat(args.today) if args.today else date.today()
    hs, sf = _systems()
    snap = Snapshot(hubspot=hs.pull(batch), salesforce=sf.pull(batch))
    model = os.environ.get("JUDGE_MODEL") or MODEL
    judge = Judge.connect(_env("OPENROUTER_API_KEY"), model, ROOT / "out" / "judge_cache.json")
    result = run_diagnosis(snap, judge, json.loads((ROOT / "ownership.json").read_text()), today)
    FINDINGS.parent.mkdir(exist_ok=True)
    FINDINGS.write_text(json.dumps({
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "batch": batch,
        "today": today.isoformat(), "records": {s: {o: len(getattr(getattr(snap, s), o)) for o in
                                                    ("companies", "contacts", "deals")} for s in ("hubspot", "salesforce")},
        "judge": {"model": model, "pairs": result.judge_calls} | judge.stats,
        "findings": result.findings, "review": result.review}, indent=1) + "\n")
    print(f"batch {batch}: {len(result.findings)} findings, {len(result.review)} for review -> "
          f"{FINDINGS.relative_to(ROOT)}")
    for (type_, system), n in sorted(Counter((f["type"], f["system"]) for f in result.findings).items()):
        print(f"  {type_:<16} {system:<11} {n}")
    print(f"judge: {result.judge_calls} pairs, {judge.stats['calls']} asked, {judge.stats['cached']} cached, "
          f"${judge.stats['cost']:.4f}")


def _ask_a_person(a: dict, b: dict) -> dict:
    return {"same": False, "confidence": 0.0, "reason": "Close names, and at least one has no website."}


def diagnose_files(args) -> None:
    today = date.fromisoformat(args.today) if args.today else date.today()
    config, mapping, ownership = (json.loads((ROOT / f).read_text())
                                  for f in ("exports.json", "mapping.json", "ownership.json"))
    try:
        ex = read_exports(args.folder, config, mapping, ownership, dates=args.dates)
    except ExportError as e:
        raise SystemExit(str(e))
    judge = _ask_a_person
    if args.judge:
        judge = Judge.connect(_env("OPENROUTER_API_KEY"), os.environ.get("JUDGE_MODEL") or MODEL,
                              ROOT / "out" / "judge_cache.json")
    result = run_diagnosis(ex.snapshot, judge, ex.ownership, today)
    notes = [*ex.notes, "Leads, and the connector's own sync settings and errors.",
             "A company with no website can't be matched to the other system, so it may be listed as missing there."]
    if not ex.linked:  # without that column every pair would read as unlinked
        result.findings = [f for f in result.findings if f["type"] != "unlinked"]
        notes.append("Whether paired records are linked by id: the Salesforce exports have no HubSpot id column.")
    findings = {"today": today.isoformat(), "findings": result.findings, "review": result.review,
                "records": {s: {o: len(getattr(getattr(ex.snapshot, s), o)) for o in
                                ("companies", "contacts", "deals")} for s in ("hubspot", "salesforce")}}
    args.out.mkdir(parents=True, exist_ok=True)  # never out/findings.json: `apply` writes from that file
    (args.out / "report.html").write_text(board.render_files(findings, ex.ownership, notes), encoding="utf-8")
    (args.out / "findings.csv").write_text(board.findings_csv(findings), encoding="utf-8-sig", newline="")
    print(f"{len(result.findings)} findings, {len(result.review)} pairs for a person -> "
          f"{args.out / 'report.html'} and findings.csv")
    if args.judge:
        print(f"judge: {result.judge_calls} pairs, ${judge.stats['cost']:.4f}")


def apply(args) -> None:
    if not FINDINGS.exists():
        raise SystemExit("no out/findings.json: run `diagnose` first")
    findings = {f["id"]: f for f in json.loads(FINDINGS.read_text())["findings"]}
    if args.safe:
        chosen = [f for f in findings.values() if f["fix"] and f["fix"]["kind"] in SAFE_KINDS
                  and f["fix"].get("value", f["fix"].get("hubspot_id")) is not None]  # blanking a field: by id only
    else:
        unknown = [i for i in args.ids if i not in findings]
        if unknown or not args.ids:
            raise SystemExit(f"name fix ids from {FINDINGS.relative_to(ROOT)} or pass --safe"
                             + (f"; not found: {unknown}" if unknown else ""))
        chosen = [findings[i] for i in args.ids]
        manual = [f["id"] for f in chosen if not f["fix"] or f["fix"]["kind"] not in SAFE_KINDS | {"set_company"}]
        if manual:
            raise SystemExit(f"{manual}: merges, creates and stale deals are made by a person, not applied")
    hs, sf = _systems()
    adapters = {"hubspot": hs, "salesforce": sf}
    outcomes = Counter()
    for f in chosen:
        fix = f["fix"]
        status = adapters[fix["system"]].apply(fix)
        outcomes[status] += 1
        new = fix.get("value", fix.get("hubspot_id", fix.get("company_id")))
        what = f"{fix['object']} {fix['id']} {fix.get('field', fix['kind'])}: {fix['expected']!r} -> {new!r}"
        print(f"{f['id']} {fix['system']:<11} {what}  [{status}]")
    print(", ".join(f"{n} {s}" for s, n in sorted(outcomes.items())) or "nothing to apply")


def score(args) -> None:
    if not (FINDINGS.exists() and ANSWER_KEY.exists()):
        raise SystemExit("need out/findings.json and data/answer_key.json: run `seed` and `diagnose` first")
    findings, key = json.loads(FINDINGS.read_text()), json.loads(ANSWER_KEY.read_text())
    if findings["batch"] != key["batch"]:
        raise SystemExit(f"findings are for batch {findings['batch']!r}, the answer key for {key['batch']!r}")
    result = scoring.score(findings, key)
    (ROOT / "out" / "score.json").write_text(json.dumps(result, indent=1) + "\n")
    out = ROOT / "docs" / "proof" / "score.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(scoring.report(result, findings["batch"], findings["generated_at"]))
    print(out.read_text())


def dashboard(args) -> None:
    import secrets
    if not (FINDINGS.exists() and ANSWER_KEY.exists()):
        raise SystemExit("need out/findings.json and data/answer_key.json: run `seed` and `diagnose` first")
    findings, key = json.loads(FINDINGS.read_text()), json.loads(ANSWER_KEY.read_text())
    result, ownership = scoring.score(findings, key), json.loads((ROOT / "ownership.json").read_text())
    if not args.serve:
        out = ROOT / "site" / "index.html"
        out.parent.mkdir(exist_ok=True)
        out.write_text(board.render(findings, result, ownership))
        print(f"public, read-only page -> {out.relative_to(ROOT)}")
        return
    token = secrets.token_urlsafe(24)
    page = board.render(findings, result, ownership, local=True)
    server = board.serve(page, findings, lambda: dict(zip(("hubspot", "salesforce"), _systems())), token, args.port)
    print(f"local page with Approve (the part after # is the key; it never reaches the server log):\n"
          f"  {server.url}/#key={token}\n(Ctrl+C stops it)", flush=True)
    try:
        server.wait()
    except KeyboardInterrupt:
        server.close()


def main() -> None:
    load_dotenv(ROOT / ".env")
    parser = argparse.ArgumentParser(prog="crm_reconcile")
    sub = parser.add_subparsers(required=True)
    p = sub.add_parser("seed", help="load the test data into HubSpot and Salesforce, write data/answer_key.json")
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--today", help="YYYY-MM-DD the data is built around (default: today, first run only)")
    p.add_argument("--batch", default="seed-v1", help="tag stamped on every record; the engine reads only this batch")
    p.add_argument("--dry-run", action="store_true", help="write the answer key only, touch no system")
    p.set_defaults(func=seed)
    p = sub.add_parser("prove-rules", help="try saves the Salesforce rules should stop; log to docs/proof/")
    p.set_defaults(func=prove_rules)
    p = sub.add_parser("diagnose", help="read both systems, write out/findings.json with a fix id per finding")
    p.add_argument("--batch", help="the tagged batch to read (default: the one in data/answer_key.json)")
    p.add_argument("--today", help="YYYY-MM-DD for the stale-deal check (default: today)")
    p.set_defaults(func=diagnose)
    p = sub.add_parser("diagnose-files", help="read CSV exports instead of the live systems: no keys, writes to neither")
    p.add_argument("folder", type=Path, help="holds hubspot/ and salesforce/ (file and column names: exports.json)")
    p.add_argument("--today", help="YYYY-MM-DD for the stale-deal check (default: today)")
    p.add_argument("--dates", choices=("mdy", "dmy"), help="how to read dates like 3/4/2027")
    p.add_argument("--judge", action="store_true", help="send unsure company pairs to Claude through OpenRouter "
                                                        "(default: nothing leaves this machine, a person checks them)")
    p.add_argument("--out", type=Path, default=ROOT / "out" / "files", help="folder for the report")
    p.set_defaults(func=diagnose_files)
    p = sub.add_parser("apply", help="write approved fixes: `apply F03 F07`, or `apply --safe` for field fixes + links")
    p.add_argument("ids", nargs="*")
    p.add_argument("--safe", action="store_true", help="every field fix and link in out/findings.json")
    p.set_defaults(func=apply)
    p = sub.add_parser("score", help="measure out/findings.json against the answer key; write docs/proof/score.md")
    p.set_defaults(func=score)
    p = sub.add_parser("dashboard", help="build site/index.html (public, read-only), or --serve it locally with Approve")
    p.add_argument("--serve", action="store_true", help="serve on 127.0.0.1 with working Approve buttons")
    p.add_argument("--port", type=int, default=8765)
    p.set_defaults(func=dashboard)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
