"""Builds the test data: one made-up company base, a HubSpot copy and a Salesforce copy that drifted, and the answer key.

Pure: no network, no clock. The same seed and `today` always give the same data. Records are system-neutral dicts;
the system adapters turn them into HubSpot and Salesforce fields. Every name, domain and phone number is made up:
domains sit under example.com (reserved) and phones in the 555-01xx range (reserved for fiction).
"""
import copy
import random
from difflib import SequenceMatcher
from dataclasses import dataclass, field
from datetime import date, timedelta

N_COMPANIES, N_CONTACTS, N_DEALS = 200, 600, 150
LINK_RATE = 0.8  # share of records in both systems that the drifted sync had already linked

_HEADS = ["Ar", "Bel", "Cor", "Dra", "El", "Fen", "Gal", "Hal", "Is", "Jor", "Kel", "Lum", "Mar", "Nor", "Ol",
          "Pra", "Quil", "Ros", "Sel", "Tor", "Ul", "Ver", "Wyn", "Xan", "Yor", "Zel", "Cal", "Dun", "Eph", "Thal"]
_TAILS = ["avia", "brook", "dex", "eon", "ford", "gard", "hurst", "ix", "kova", "lan", "mont", "nara", "ova", "pine",
          "quist", "rion", "sett", "tera", "vane", "wick", "yara", "zon", "cliff", "ora", "ventis"]
_KINDS = ["Analytics", "Labs", "Software", "Health", "Logistics", "Systems", "Robotics", "Capital", "Retail",
          "Networks", "Energy", "Learning", "Security", "Foods", "Media"]
INDUSTRIES = {"Analytics": "technology", "Labs": "technology", "Software": "technology", "Health": "healthcare",
              "Logistics": "transportation", "Systems": "technology", "Robotics": "manufacturing",
              "Capital": "finance", "Retail": "retail", "Networks": "telecommunications", "Energy": "energy",
              "Learning": "education", "Security": "technology", "Foods": "food", "Media": "media"}
_FIRST = ["Ana", "Ben", "Carla", "Dev", "Elena", "Femi", "Grace", "Hugo", "Ines", "Jon", "Kenji", "Lena", "Marco",
          "Nadia", "Omar", "Priya", "Quinn", "Rosa", "Sam", "Tara", "Umar", "Vera", "Wes", "Ximena", "Yusuf", "Zoe",
          "Aiko", "Bruno", "Chloe", "Dario", "Esme", "Felix", "Gita", "Hana", "Ivan", "Julia", "Kofi", "Luca", "Maya",
          "Nico", "Olga", "Pablo", "Rafa", "Sofia", "Theo", "Uma", "Viktor", "Wren", "Yara", "Zain"]
_LAST = ["Alvarez", "Brooks", "Chen", "Diaz", "Evans", "Fischer", "Garcia", "Hughes", "Ito", "Jensen", "Kim",
         "Lopez", "Moreno", "Novak", "Okafor", "Patel", "Quist", "Rossi", "Silva", "Tanaka", "Usman", "Vogel",
         "Walsh", "Xu", "Yilmaz", "Zimmer", "Abara", "Bianchi", "Castro", "Dubois", "Eriksen", "Farouk", "Gomez",
         "Haddad", "Iqbal", "Jovanovic", "Kowalski", "Lindqvist", "Mensah", "Nakamura", "Ortiz", "Petrov", "Reyes",
         "Schmidt", "Tremblay", "Ueda", "Varga", "Wagner", "Yamada", "Zapata"]
_TITLES = ["VP Sales", "RevOps Manager", "Head of Marketing", "CFO", "Sales Director", "Marketing Ops Lead",
           "CEO", "Account Executive", "Director of Operations", "CTO"]
_CITIES = ["Austin", "Denver", "Chicago", "Boston", "Seattle", "Atlanta", "Toronto", "Portland", "Raleigh", "Miami"]
OPEN_STAGES = ["prospecting", "qualification", "proposal", "negotiation"]
CLOSED_STAGES = ["closed_won", "closed_lost"]
LIFECYCLES = ["lead", "marketingqualifiedlead", "salesqualifiedlead", "opportunity", "customer"]


@dataclass
class System:
    companies: list[dict] = field(default_factory=list)
    contacts: list[dict] = field(default_factory=list)
    deals: list[dict] = field(default_factory=list)


@dataclass
class Dataset:
    hubspot: System
    salesforce: System
    answer_key: list[dict]
    decoys: list[dict]
    linked: dict[str, set[str]] = field(default_factory=dict)  # seed keys whose Salesforce record holds the HubSpot id


_AREAS = [201, 202, 206, 212, 213, 214, 216, 303, 305, 312, 313, 404, 407, 410, 412, 415, 503, 504, 512, 602, 612,
          614, 615, 617, 619, 646, 702, 704, 713, 720, 737, 763, 801, 813, 818, 832, 919, 925, 971, 978]


class _Phones:
    """Hands out unique made-up numbers: +1 <area> 555 01xx (555-0100..0199 is reserved for fiction)."""

    def __init__(self, rng: random.Random):
        self.rng, self.used = rng, set()

    def __call__(self) -> str:
        while True:
            phone = f"+1 {self.rng.choice(_AREAS)} 555 01{self.rng.randint(0, 99):02d}"
            if phone not in self.used:
                self.used.add(phone)
                return phone


def _alike(a: str, b: str) -> bool:
    a, b = a.lower(), b.lower()  # SequenceMatcher.ratio is not symmetric: check both ways
    return max(SequenceMatcher(None, a, b).ratio(), SequenceMatcher(None, b, a).ratio()) >= 0.75


def _companies(rng: random.Random, phones: _Phones, n: int) -> list[dict]:
    out, brands = [], []
    while len(out) < n:
        kind = rng.choice(_KINDS)
        brand = rng.choice(_HEADS) + rng.choice(_TAILS)
        if any(_alike(brand, b) for b in brands):
            continue  # real companies rarely have near-identical names; keep fuzzy matching honest
        brands.append(brand)
        name = f"{brand} {kind}"
        out.append({
            "seed_key": f"co-{len(out) + 1:03d}",
            "name": name,
            "domain": name.lower().replace(" ", "") + ".example.com",
            "phone": phones(),
            "industry": INDUSTRIES[kind],
            "employees": rng.choice([25, 40, 60, 85, 120, 180, 250, 400, 650, 900]),
            "city": rng.choice(_CITIES),
        })
    return out


def _contacts(rng: random.Random, phones: _Phones, companies: list[dict], n: int) -> list[dict]:
    out, names = [], set()
    while len(out) < n:
        co = companies[len(out) % len(companies)]
        first, last = rng.choice(_FIRST), rng.choice(_LAST)
        if (first, last) in names:  # same-name people are planted on purpose as decoys, not left to chance
            continue
        names.add((first, last))
        email = f"{first}.{last}@{co['domain']}".lower()
        out.append({
            "seed_key": f"ct-{len(out) + 1:03d}",
            "first_name": first,
            "last_name": last,
            "email": email,
            "title": rng.choice(_TITLES),
            "phone": phones(),
            "company": co["seed_key"],
            "lifecycle": rng.choice(LIFECYCLES),
        })
    return out


def _deals(rng: random.Random, companies: list[dict], today: date, n: int) -> list[dict]:
    out = []
    for i in range(n):
        co = rng.choice(companies)
        if rng.random() < 0.6:
            stage, close = rng.choice(OPEN_STAGES), today + timedelta(days=rng.randint(15, 180))
        else:
            stage, close = rng.choice(CLOSED_STAGES), today - timedelta(days=rng.randint(10, 300))
        out.append({
            "seed_key": f"dl-{i + 1:03d}",
            "name": f"{co['name']} - {rng.choice(['New business', 'Expansion', 'Renewal'])}",
            "amount": rng.choice(range(8_000, 150_001, 500)),
            "stage": stage,
            "close_date": close.isoformat(),
            "company": co["seed_key"],
        })
    return out


class _Planter:
    """Plants issues into the two copies. Each base record carries at most one planted issue or decoy."""

    def __init__(self, rng: random.Random, phones: _Phones, ds: Dataset, today: date):
        self.rng, self.phones, self.ds, self.today = rng, phones, ds, today
        self.used: set[str] = set()
        base = ds.hubspot
        self.base_keys = {r["seed_key"] for r in base.companies + base.contacts + base.deals}

    def _pick(self, records: list[dict], where=lambda r: True) -> dict:
        r = self.rng.choice([r for r in records
                             if r["seed_key"] in self.base_keys and r["seed_key"] not in self.used and where(r)])
        self.used.add(r["seed_key"])
        return r

    def _issue(self, type_: str, system: str, object_: str, seed_keys: list[str], note: str, **extra) -> None:
        self.ds.answer_key.append({"id": f"I{len(self.ds.answer_key) + 1:02d}", "type": type_, "system": system,
                                   "object": object_, "seed_keys": seed_keys, "note": note, **extra})

    def one_system_only(self, system_name: str, spare_companies: list[dict], spare_contacts: list[dict]) -> None:
        system = getattr(self.ds, system_name)
        for co in spare_companies:
            system.companies.append(co)
            self._issue("one_system_only", system_name, "companies", [co["seed_key"]],
                        "Company never synced to the other system.")
        for ct in spare_contacts:
            system.contacts.append(ct)
            self._issue("one_system_only", system_name, "contacts", [ct["seed_key"]],
                        "Contact never synced to the other system.")

    def _decoy(self, kind: str, object_: str, seed_keys: list[str], note: str) -> None:
        self.ds.decoys.append({"id": f"D{len(self.ds.decoys) + 1:02d}", "kind": kind, "object": object_,
                               "seed_keys": seed_keys, "note": note})

    def _add_to_both(self, object_: str, record: dict) -> None:
        for system in (self.ds.hubspot, self.ds.salesforce):
            getattr(system, object_).append(copy.deepcopy(record))

    def _in(self, system: System, object_: str, key: str) -> dict:
        return next(r for r in getattr(system, object_) if r["seed_key"] == key)

    def decoys(self) -> None:
        """Near-misses an honest engine must not flag."""
        for n in range(1, 4):
            co = self._pick(self.ds.hubspot.companies)
            twin = co | {"seed_key": f"co-d{n}", "name": co["name"] + " Partners",
                         "domain": co["name"].lower().replace(" ", "") + "partners.example.com",
                         "phone": self.phones()}
            self._add_to_both("companies", twin)
            self._decoy("similar_company_name", "companies", [co["seed_key"], twin["seed_key"]],
                        "Similar name, different domain: two different companies.")
        for n in range(1, 3):
            ct = self._pick(self.ds.hubspot.contacts)
            taken = {c["email"] for c in self.ds.hubspot.contacts}
            other = self.rng.choice([c for c in self.ds.hubspot.companies[:N_COMPANIES] if c["seed_key"] != ct["company"]
                                     and f"{ct['first_name']}.{ct['last_name']}@{c['domain']}".lower() not in taken])
            twin = ct | {"seed_key": f"ct-d{n}", "company": other["seed_key"], "phone": self.phones(),
                         "email": f"{ct['first_name']}.{ct['last_name']}@{other['domain']}".lower()}
            self._add_to_both("contacts", twin)
            self._decoy("same_contact_name", "contacts", [ct["seed_key"], twin["seed_key"]],
                        "Same name, different email and company: two different people.")
        for _ in range(2):
            co = self._pick(self.ds.hubspot.companies)
            sf = self._in(self.ds.salesforce, "companies", co["seed_key"])
            _, area, exchange, line = sf["phone"].split()
            sf["phone"] = f"({area}) {exchange}-{line}"
            self._decoy("phone_format", "companies", [co["seed_key"]], "Same phone number, written differently.")
        ct = self._pick(self.ds.hubspot.contacts)
        sf = self._in(self.ds.salesforce, "contacts", ct["seed_key"])
        local, domain = sf["email"].split("@")  # on the Salesforce side: HubSpot lowercases emails
        sf["email"] = ".".join(part.capitalize() for part in local.split(".")) + "@" + domain
        self._decoy("email_case", "contacts", [ct["seed_key"]], "Same email, different letter case.")

    def stale_deals(self) -> None:
        for _ in range(6):
            hs = self._pick(self.ds.hubspot.deals, lambda d: d["stage"] in OPEN_STAGES)
            past = (self.today - timedelta(days=self.rng.randint(30, 120))).isoformat()
            for system in (self.ds.hubspot, self.ds.salesforce):
                next(d for d in system.deals if d["seed_key"] == hs["seed_key"])["close_date"] = past
            self._issue("stale", "both", "deals", [hs["seed_key"]],
                        "Open deal whose close date has passed: nobody updated or closed it.")

    def orphan_contacts(self, system_name: str) -> None:
        for _ in range(3):
            ct = self._pick(getattr(self.ds, system_name).contacts)
            ct["company"] = None
            self._issue("orphan_contact", system_name, "contacts", [ct["seed_key"]],
                        "Contact has no company here; the other system still links it.")

    def field_conflicts(self) -> None:
        """Changes one field on one side of a record that exists in both systems."""
        is_open = lambda d: d["stage"] in OPEN_STAGES
        plan = [("deals", "amount", is_open), ("deals", "amount", lambda d: True),
                ("deals", "stage", is_open), ("deals", "stage", is_open),
                ("deals", "close_date", is_open), ("deals", "close_date", is_open),
                ("companies", "phone", None), ("companies", "industry", None),
                ("contacts", "title", None), ("contacts", "phone", None)]
        for object_, field_, where in plan:
            hs = self._pick(getattr(self.ds.hubspot, object_), where or (lambda r: True))
            sf = next(r for r in getattr(self.ds.salesforce, object_) if r["seed_key"] == hs["seed_key"])
            target = self.rng.choice([hs, sf])
            old = target[field_]
            target[field_] = self._changed(field_, old)
            side = "HubSpot" if target is hs else "Salesforce"
            self._issue("field_conflict", "both", object_, [hs["seed_key"]],
                        f"{field_} differs: {side} was edited and the sync did not carry it.", field=field_)

    def _changed(self, field_: str, old):
        rng = self.rng
        if field_ == "amount":
            return old + rng.choice(range(2_000, 30_001, 500))
        if field_ == "stage":
            return rng.choice([s for s in OPEN_STAGES if s != old])
        if field_ == "close_date":
            return (date.fromisoformat(old) + timedelta(days=rng.randint(20, 75))).isoformat()
        if field_ == "phone":
            return self.phones()
        if field_ == "industry":
            return rng.choice(sorted({v for v in INDUSTRIES.values() if v != old}))
        if field_ == "title":
            return rng.choice([t for t in _TITLES if t != old])
        raise ValueError(field_)

    def duplicates(self, system_name: str) -> None:
        system = getattr(self.ds, system_name)
        for fuzzy, suffix in [(False, " Inc"), (False, " Group"), (True, ", Inc."), (True, " Co.")]:
            co = self._pick(system.companies)
            dup = co | {"seed_key": co["seed_key"] + "-dup", "name": co["name"] + suffix,
                        "domain": "" if fuzzy else co["domain"], "phone": self.phones()}
            system.companies.append(dup)
            how = "no domain, name variant" if fuzzy else "same domain, name variant"
            self._issue("duplicate", system_name, "companies", [co["seed_key"], dup["seed_key"]],
                        f"Second company record: {how}.", fuzzy=fuzzy)
        ct = self._pick(system.contacts)
        if system_name == "hubspot":  # HubSpot refuses a second contact with the same email: use an alias
            local, domain = ct["email"].split("@")
            email, how = f"{ct['first_name'][0]}{ct['last_name']}@{domain}".lower(), "same person, alias email"
        else:
            email, how = ct["email"].capitalize(), "same email, different case"
        dup = ct | {"seed_key": ct["seed_key"] + "-dup", "email": email, "title": ""}
        system.contacts.append(dup)
        self._issue("duplicate", system_name, "contacts", [ct["seed_key"], dup["seed_key"]],
                    f"Second contact record: {how}.", fuzzy=False)


def generate(seed: int, today: date) -> Dataset:
    rng = random.Random(seed)
    phones = _Phones(rng)
    all_companies = _companies(rng, phones, N_COMPANIES + 4)
    companies, spare_companies = all_companies[:N_COMPANIES], all_companies[N_COMPANIES:]
    all_contacts = _contacts(rng, phones, companies, N_CONTACTS + 4)
    contacts, spare_contacts = all_contacts[:N_CONTACTS], all_contacts[N_CONTACTS:]
    base = System(companies, contacts, _deals(rng, companies, today, N_DEALS))
    ds = Dataset(hubspot=copy.deepcopy(base), salesforce=copy.deepcopy(base), answer_key=[], decoys=[])
    plant = _Planter(rng, phones, ds, today)
    for system_name in ("hubspot", "salesforce"):
        plant.duplicates(system_name)
    plant.one_system_only("hubspot", spare_companies[:2], spare_contacts[:2])
    plant.one_system_only("salesforce", spare_companies[2:], spare_contacts[2:])
    plant.field_conflicts()
    plant.orphan_contacts("hubspot")
    plant.orphan_contacts("salesforce")
    plant.stale_deals()
    plant.decoys()
    for object_ in ("companies", "contacts"):
        sf_keys = {r["seed_key"] for r in getattr(ds.salesforce, object_)}
        pairs = sorted(r["seed_key"] for r in getattr(ds.hubspot, object_) if r["seed_key"] in sf_keys)
        ds.linked[object_] = set(rng.sample(pairs, round(len(pairs) * LINK_RATE)))
    return ds
