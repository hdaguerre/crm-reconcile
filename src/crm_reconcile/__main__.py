"""Command line: `python -m crm_reconcile seed` loads the test data into both systems and writes the answer key."""
import argparse
import json
import os
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

from .http import Http
from .hubspot import API as HUBSPOT_API, HubSpot
from .salesforce import Salesforce
from .seed import generate

ROOT = Path(__file__).resolve().parents[2]
ANSWER_KEY = ROOT / "data" / "answer_key.json"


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
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
