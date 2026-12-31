# Score against the answer key

Batch `seed-v2`, diagnosed 2026-12-30T23:58:07+00:00. Answer key: `data/answer_key.json`.

**Found 40 of 40 planted issues. False flags: 0. Decoys flagged: 0 of 8.**

| Issue type | Planted | Found |
|---|---|---|
| duplicate | 10 | 10 |
| one_system_only | 8 | 8 |
| field_conflict | 10 | 10 |
| orphan_contact | 6 | 6 |
| stale | 6 | 6 |

- Fuzzy duplicates (names the code can't decide, sent to Claude): 4 of 4 found.
- Sent to a person (judge below the confidence bar): 0.
- Link fixes proposed (same record in both systems, no HubSpot id in Salesforce yet): 161.
- Claude (`anthropic/claude-opus-5.6`): 4 pairs judged. With an empty cache that is 4 calls, 1384 input / 265 output tokens, $0.0108. This run: 0 calls, 4 from cache, $0.0000.
