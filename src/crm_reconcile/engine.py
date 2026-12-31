"""The diagnosis: pairs records across HubSpot and Salesforce, flags the five issue types, proposes fixes.

Pure: no network. Code decides every exact match and every field conflict; the judge (a model) is asked only about
company pairs where a domain is missing and the names are close. Seed keys pass through to the output for scoring
and are never used to match.
"""
import re
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher
from typing import Callable

from .seed import OPEN_STAGES, System

SYSTEMS = ("hubspot", "salesforce")
NAME_SIMILARITY = 0.85  # company names at least this similar (after dropping legal suffixes) go to the judge
CONFIDENCE_BAR = 0.8  # the judge's answer below this goes to a person, not to the findings
_LEGAL = re.compile(r"\b(inc|co|corp|corporation|llc|ltd|group|gmbh|sa)\b\.?")
Judge = Callable[[dict, dict], dict]  # (record a, record b) -> {"same": bool, "confidence": float, "reason": str}


@dataclass
class Snapshot:
    hubspot: System
    salesforce: System


@dataclass
class Diagnosis:
    findings: list[dict] = field(default_factory=list)
    review: list[dict] = field(default_factory=list)  # judge answers below the confidence bar: a person decides
    judge_calls: int = 0


def domain(value: str | None) -> str:
    """'https://www.Acme.example.com/' and 'acme.example.com' -> 'acme.example.com'."""
    v = (value or "").strip().lower()
    v = re.sub(r"^[a-z]+://", "", v).removeprefix("www.")
    return v.split("/")[0]


def company_name(value: str) -> str:
    """'Wynix Retail, Inc.' -> 'wynix retail': lower case, no legal suffix, no punctuation."""
    v = _LEGAL.sub(" ", value.lower())
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", v).split())


def _close_to(name: str) -> Callable[[str], bool]:
    """A test for names close to this one; both already through `company_name`. The length and letter-count checks
    are upper bounds on the ratio: they skip hopeless pairs fast and never change an answer."""
    matcher = SequenceMatcher(None, "", name)  # it caches its second sequence, so one matcher serves every name

    def close(other: str) -> bool:
        if not name or not other or 2 * min(len(name), len(other)) < NAME_SIMILARITY * (len(name) + len(other)):
            return False
        if name == other:
            return True
        matcher.set_seq1(other)
        return matcher.quick_ratio() >= NAME_SIMILARITY and (
            matcher.ratio() >= NAME_SIMILARITY or SequenceMatcher(None, name, other).ratio() >= NAME_SIMILARITY)
    return close


def _ref(system: str, r: dict) -> dict:
    """A record as a finding names it: where it lives, and a label and detail a person can read."""
    if "first_name" in r:
        label, detail = " ".join(filter(None, (r["first_name"], r["last_name"]))), r.get("email")
    elif "stage" in r:
        label, detail = r.get("name"), f"{r.get('stage')}, closes {r.get('close_date')}"
    else:
        label, detail = r.get("name"), r.get("domain")
    return {"system": system, "id": r["id"], "seed_key": r.get("seed_key"), "label": label or "(no name)",
            "detail": detail}


class _Groups:
    """Union-find over record ids."""

    def __init__(self):
        self.parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: str, b: str) -> None:
        self.parent[self.find(a)] = self.find(b)

    def sets(self) -> list[set[str]]:
        out: dict[str, set[str]] = {}
        for x in self.parent:
            out.setdefault(self.find(x), set()).add(x)
        return [s for s in out.values() if len(s) > 1]


def _union_by(groups: _Groups, records: list[dict], key) -> None:
    first: dict = {}
    for r in records:
        k = key(r)
        if k:
            if k in first:
                groups.union(first[k], r["id"])
            else:
                first[k] = r["id"]


class _Run:
    def __init__(self, snap: Snapshot, judge: Judge, ownership: dict, today: date):
        self.snap, self.judge, self.ownership, self.today = snap, judge, ownership, today
        self.out = Diagnosis()

    def add(self, type_: str, object_: str, system: str, records: list[dict], reason: str, fix: dict | None,
            **extra) -> None:
        self.out.findings.append({"id": f"F{len(self.out.findings) + 1:03d}", "type": type_, "object": object_,
                                  "system": system, "records": records, "reason": reason, "fix": fix, **extra})

    def duplicates(self, system_name: str) -> None:
        system: System = getattr(self.snap, system_name)
        for object_, keys in [
            ("companies", [lambda r: domain(r["domain"])]),
            ("contacts", [lambda r: (r["email"] or "").lower(),
                          lambda r: (r["first_name"].lower(), r["last_name"].lower(), r["company"])
                          if r["company"] and r["first_name"] and r["last_name"] else None]),
        ]:
            records = getattr(system, object_)
            groups = _Groups()
            for key in keys:
                _union_by(groups, records, key)
            by_id = {r["id"]: r for r in records}
            for ids in groups.sets():
                members = sorted((by_id[i] for i in ids), key=lambda r: r["id"])
                self.add("duplicate", object_, system_name, [_ref(system_name, r) for r in members],
                         "Same domain, email, or same person at the same company.",
                         {"kind": "merge", "system": system_name, "object": object_,
                          "ids": [r["id"] for r in members]}, fuzzy=False)


    def fuzzy_duplicates(self, system_name: str) -> None:
        """A company with no domain against every other company in its system: close names go to the judge."""
        companies = sorted(getattr(self.snap, system_name).companies, key=lambda r: r["id"])
        names = {r["id"]: company_name(r["name"] or "") for r in companies}
        seen = set()
        for a in companies:
            if domain(a["domain"]):
                continue
            close = _close_to(names[a["id"]])
            for b in companies:
                pair_ids = frozenset((a["id"], b["id"]))
                if b is a or pair_ids in seen or not close(names[b["id"]]):
                    continue
                seen.add(pair_ids)
                self.out.judge_calls += 1
                answer = self.judge(a, b)
                pair = sorted((a, b), key=lambda r: r["id"])
                refs = [_ref(system_name, r) for r in pair]
                if answer["confidence"] < CONFIDENCE_BAR:
                    self.out.review.append({"object": "companies", "system": system_name, "records": refs,
                                            "judge": answer})
                elif answer["same"]:
                    self.add("duplicate", "companies", system_name, refs, answer["reason"],
                             {"kind": "merge", "system": system_name, "object": "companies",
                              "ids": [r["id"] for r in pair]}, fuzzy=True, confidence=answer["confidence"])


    # -- pairing across systems --------------------------------------------------------------------
    def _agreement(self, object_: str, a: dict, b: dict) -> int:
        """How many owned fields two records agree on: breaks ties when a key matches more than one record."""
        return sum(_same(f, a.get(f), b.get(f)) for f in self.ownership[object_])

    def _pair_by_key(self, object_: str, hs: list[dict], sf: list[dict], hs_key, sf_key=None
                     ) -> list[tuple[dict, dict]]:
        sf_key = sf_key or hs_key
        by_key: dict = {}
        for r in hs:
            if hs_key(r):
                by_key.setdefault(hs_key(r), []).append(r)
        candidates = sorted(((self._agreement(object_, h, r), h["id"], r["id"], h, r)
                             for r in sf if sf_key(r) for h in by_key.get(sf_key(r), [])),
                            key=lambda c: (-c[0], c[1], c[2]))
        pairs, used = [], set()
        for _, hid, sid, h, r in candidates:
            if hid not in used and sid not in used:
                used |= {hid, sid}
                pairs.append((h, r))
        return pairs

    def pair(self) -> None:
        """self.pairs[object] = [(hubspot record, salesforce record)]: by link, then domain/email, then deal name."""
        self.pairs: dict[str, list[tuple[dict, dict]]] = {}
        keys = {"companies": lambda r: domain(r["domain"]), "contacts": lambda r: (r["email"] or "").lower()}
        for object_ in ("companies", "contacts"):
            hs, sf = getattr(self.snap.hubspot, object_), getattr(self.snap.salesforce, object_)
            hs_by_id = {r["id"]: r for r in hs}
            linked = [(hs_by_id[r["hubspot_id"]], r) for r in sf if r.get("hubspot_id") in hs_by_id]
            done = {h["id"] for h, _ in linked} | {r["id"] for _, r in linked}
            matched = self._pair_by_key(object_, [r for r in hs if r["id"] not in done],
                                        [r for r in sf if r["id"] not in done], keys[object_])
            for h, r in matched:
                self.add("unlinked", object_, "both", [_ref("hubspot", h), _ref("salesforce", r)],
                         f"Same {'domain' if object_ == 'companies' else 'email'}, but Salesforce does not hold the "
                         "HubSpot id yet.",
                         {"kind": "link", "system": "salesforce", "object": object_, "id": r["id"],
                          "hubspot_id": h["id"], "expected": r.get("hubspot_id")})
            self.pairs[object_] = linked + matched
        company_pair = {r["id"]: h["id"] for h, r in self.pairs["companies"]}
        self.pairs["deals"] = self._pair_by_key(
            "deals", self.snap.hubspot.deals, self.snap.salesforce.deals,
            lambda r: (r["company"], company_name(r["name"])) if r["company"] and r["name"] else None,
            lambda r: (company_pair.get(r["company"]), company_name(r["name"])) if r["company"] in company_pair
            and r["name"] else None)

    def one_system_only(self) -> None:
        in_duplicates = {x["id"] for f in self.out.findings if f["type"] == "duplicate" for x in f["records"]}
        in_duplicates |= {x["id"] for f in self.out.review for x in f["records"] if not x["detail"]}  # may be one: a
        # company with no domain that waits for a person must not also be listed as one to create
        for object_ in ("companies", "contacts", "deals"):
            paired = {r["id"] for pair in self.pairs[object_] for r in pair}
            for system_name in SYSTEMS:
                other = "salesforce" if system_name == "hubspot" else "hubspot"
                for r in getattr(getattr(self.snap, system_name), object_):
                    if r["id"] not in paired and r["id"] not in in_duplicates:
                        self.add("one_system_only", object_, system_name, [_ref(system_name, r)],
                                 f"No matching record in {other}.",
                                 {"kind": "create", "system": other, "object": object_, "from_id": r["id"]})


    def field_conflicts(self) -> None:
        for object_ in ("companies", "contacts", "deals"):
            for h, r in self.pairs[object_]:
                for field_, rule in self.ownership[object_].items():
                    if _same(field_, h.get(field_), r.get(field_)):
                        continue
                    owner = rule["owner"]
                    other, target = ("salesforce", r) if owner == "hubspot" else ("hubspot", h)
                    values = {"hubspot": h.get(field_), "salesforce": r.get(field_)}
                    self.add("field_conflict", object_, "both", [_ref("hubspot", h), _ref("salesforce", r)],
                             f"{field_} differs; {owner} owns it: {rule['why']}",
                             {"kind": "update", "system": other, "object": object_, "id": target["id"],
                              "field": field_, "value": values[owner], "expected": values[other]}, field=field_, values=values)


    def orphan_contacts(self) -> None:
        company_pair = {"hubspot": {h["id"]: r["id"] for h, r in self.pairs["companies"]},
                        "salesforce": {r["id"]: h["id"] for h, r in self.pairs["companies"]}}
        for h, r in self.pairs["contacts"]:
            sides = {"hubspot": h, "salesforce": r}
            for system_name, other in (("hubspot", "salesforce"), ("salesforce", "hubspot")):
                me, them = sides[system_name], sides[other]
                if me["company"]:
                    continue
                target = company_pair[other].get(them["company"]) if them["company"] else None
                fix = ({"kind": "set_company", "system": system_name, "object": "contacts", "id": me["id"],
                        "company_id": target, "expected": None} if target else None)
                self.add("orphan_contact", "contacts", system_name, [_ref(system_name, me), _ref(other, them)],
                         f"No company in {system_name}" + (f"; {other} links it to one." if target else
                                                           " and none to copy from the other system."), fix)

    def stale_deals(self) -> None:
        today = self.today.isoformat()
        is_stale = lambda d: d["stage"] in OPEN_STAGES and d["close_date"] and d["close_date"] < today
        for h, r in self.pairs["deals"]:
            stale_in = [n for n, d in (("hubspot", h), ("salesforce", r)) if is_stale(d)]
            if stale_in:
                self.add("stale", "deals", "both" if len(stale_in) == 2 else stale_in[0],
                         [_ref("hubspot", h), _ref("salesforce", r)],
                         f"Open, but the close date ({r['close_date']}) has passed: the owner should update or close it.",
                         {"kind": "review_close_date", "system": "salesforce", "object": "deals", "id": r["id"]})


def _same(field_: str, a, b) -> bool:
    if field_ == "phone":
        return _digits(a) == _digits(b)
    if isinstance(a, str) and isinstance(b, str):
        return a.strip().lower() == b.strip().lower()
    return a == b


def _digits(value) -> str:
    return re.sub(r"\D", "", value or "")[-10:]


def diagnose(snap: Snapshot, judge: Judge, ownership: dict, today: date) -> Diagnosis:
    run = _Run(snap, judge, ownership, today)
    for system_name in SYSTEMS:
        run.duplicates(system_name)
        run.fuzzy_duplicates(system_name)
    run.pair()
    run.one_system_only()
    run.field_conflicts()
    run.orphan_contacts()
    run.stale_deals()
    return run.out
