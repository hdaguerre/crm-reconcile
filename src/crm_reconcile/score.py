"""Scores a diagnosis against the answer key: what was found, what was missed, what was flagged that wasn't planted.

A finding matches a planted issue when type, system, object, the set of seed keys and (for conflicts) the field
are all the same. `unlinked` findings are link fixes, not planted issues: they are counted, not scored.
"""

ISSUE_TYPES = ("duplicate", "one_system_only", "field_conflict", "orphan_contact", "stale")


def _match_key(item: dict, keys) -> tuple:
    return item["type"], item["system"], item["object"], frozenset(keys), item.get("field")


def score(findings: dict, answer_key: dict) -> dict:
    planted = {_match_key(i, i["seed_keys"]): i for i in answer_key["issues"]}
    flagged = {}
    for f in findings["findings"]:
        if f["type"] in ISSUE_TYPES:
            flagged[_match_key(f, (r["seed_key"] for r in f["records"]))] = f
    hits = planted.keys() & flagged.keys()
    extras = [flagged[k] for k in flagged if k not in planted]
    extra_keys = {r["seed_key"] for f in extras for r in f["records"]}
    in_review = [{r["seed_key"] for r in item["records"]} for item in findings.get("review", [])]
    per_type = {t: {"planted": 0, "found": 0} for t in ISSUE_TYPES}
    for k, issue in planted.items():
        per_type[issue["type"]]["planted"] += 1
        per_type[issue["type"]]["found"] += k in hits
    fuzzy = [k for k, i in planted.items() if i.get("fuzzy")]
    return {
        "planted": len(planted), "found": len(hits),
        "per_type": per_type,
        "fuzzy": {"planted": len(fuzzy), "found": sum(k in hits for k in fuzzy)},
        "missed": [{"id": i["id"], "type": i["type"], "in_review": set(i["seed_keys"]) in in_review}
                   for k, i in sorted(planted.items(), key=lambda kv: kv[1]["id"]) if k not in hits],
        "false_flags": sorted(f["id"] for f in extras),
        "decoys": len(answer_key["decoys"]),
        "decoys_flagged": sorted(d["id"] for d in answer_key["decoys"] if extra_keys & set(d["seed_keys"])),
        "review": len(findings.get("review", [])),
        "links_proposed": sum(f["type"] == "unlinked" for f in findings["findings"]),
        "matches": {flagged[k]["id"]: planted[k]["id"] for k in sorted(hits, key=lambda k: flagged[k]["id"])},
        "judge": findings["judge"],
    }


def report(s: dict, batch: str, when: str) -> str:
    """The score as markdown, for docs/proof/: every number in it is measured on the live run."""
    j = s["judge"]
    lines = [f"# Score against the answer key", "",
             f"Batch `{batch}`, diagnosed {when}. Answer key: `data/answer_key.json`.", "",
             f"**Found {s['found']} of {s['planted']} planted issues. False flags: {len(s['false_flags'])}. "
             f"Decoys flagged: {len(s['decoys_flagged'])} of {s['decoys']}.**", "",
             "| Issue type | Planted | Found |", "|---|---|---|"]
    lines += [f"| {t} | {v['planted']} | {v['found']} |" for t, v in s["per_type"].items()]
    lines += ["", f"- Fuzzy duplicates (names the code can't decide, sent to Claude): "
                  f"{s['fuzzy']['found']} of {s['fuzzy']['planted']} found.",
              f"- Sent to a person (judge below the confidence bar): {s['review']}.",
              f"- Link fixes proposed (same record in both systems, no HubSpot id in Salesforce yet): "
              f"{s['links_proposed']}.",
              f"- Claude (`{j['model']}`): {j['pairs']} pairs judged. With an empty cache that is {j['pairs']} calls, "
              f"{j['cold']['input_tokens']} input / {j['cold']['output_tokens']} output tokens, "
              f"${j['cold']['cost']:.4f}. This run: {j['calls']} calls, {j['cached']} from cache, ${j['cost']:.4f}."]
    if s["missed"]:
        lines += ["", "Missed: " + ", ".join(f"{m['id']} ({m['type']}{', in review' if m['in_review'] else ''})"
                                           for m in s["missed"])]
    if s["false_flags"]:
        lines += ["", "False flags: " + ", ".join(s["false_flags"])
                  + (f" (decoys: {', '.join(s['decoys_flagged'])})" if s["decoys_flagged"] else "")]
    return "\n".join(lines) + "\n"
