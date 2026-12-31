"""Reads CSV exports from HubSpot and Salesforce into the engine's terms. No network and no keys.

What can't be read safely stops the run with the file, row and value named: a guessed date, amount or stage would
come out as a false finding. What can be left out (a field one side doesn't export) is dropped from the comparison
and written down in `notes`, so the report says what it didn't look at.
"""
import csv
import io
import re
from dataclasses import dataclass, field
from pathlib import Path

from .engine import Snapshot
from .seed import System

REQUIRED = {"companies": ("id", "name", "domain"),
            "contacts": ("id", "first_name", "last_name", "email", "company"),
            "deals": ("id", "name", "stage", "close_date", "company")}
_AMOUNT = re.compile(r"-?(\d+|\d{1,3}(,\d{3})+)(\.\d+)?")


class ExportError(ValueError):
    """An export that can't be read safely; the message says where and what to change."""


@dataclass
class Exports:
    snapshot: Snapshot
    ownership: dict  # only the fields both systems exported
    linked: bool  # Salesforce exported a HubSpot id column, so a missing link means something
    notes: list[str] = field(default_factory=list)


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _rows(path: Path, where: str) -> tuple[list[str], list[dict]]:
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:  # Salesforce reports export as Latin-1 unless told otherwise
        text = raw.decode("cp1252", errors="replace")
    reader = csv.DictReader(io.StringIO(text, newline=""))
    try:
        return list(reader.fieldnames or []), list(reader)
    except csv.Error as e:
        raise ExportError(f"{where}: not a readable CSV ({e})") from None


def _number(text: str, at: str) -> int | float:
    bare = re.sub(r"^[^\d-]+|[^\d]+$", "", text.strip())
    if not _AMOUNT.fullmatch(bare):
        raise ExportError(f"{at}: can't tell what number {text!r} is; export it as 1234.50")
    n = float(bare.replace(",", ""))
    return int(n) if n.is_integer() else n


def _date(text: str, at: str, order: str | None) -> str:
    if m := re.match(r"(\d{4})-(\d{2})-(\d{2})", text):
        year, month, day = m.groups()
    elif m := re.match(r"(\d{1,2})[/.](\d{1,2})[/.](\d{4})", text):
        if not order:
            raise ExportError(f"{at}: {text!r} could be read two ways; pass --dates mdy or --dates dmy")
        first, second, year = m.groups()
        month, day = (first, second) if order == "mdy" else (second, first)
    else:
        raise ExportError(f"{at}: can't read the date {text!r}; export it as YYYY-MM-DD")
    if not (1 <= int(month) <= 12 and 1 <= int(day) <= 31):
        raise ExportError(f"{at}: {text!r} isn't a date with --dates {order}" if order else f"{at}: {text!r} isn't a date")
    return f"{year}-{int(month):02d}-{int(day):02d}"


def _id(system_name: str, text: str) -> str:
    """Salesforce writes one id as 15 or 18 characters (the last 3 are a checksum); HubSpot can list several
    companies on one record, and the lowest is used, as when reading HubSpot directly."""
    if system_name == "salesforce":
        return text[:15] if len(text) == 18 else text
    return min((p.strip() for p in text.split(";") if p.strip()), key=lambda p: (len(p), p), default="")


def read_exports(folder: Path, config: dict, mapping: dict, ownership: dict, dates: str | None = None) -> Exports:
    folder = Path(folder)
    stages = {_squash(label): stage for stage, labels in config["stages"].items() for label in labels}
    unknown_stages, unknown_industries = set(), set()
    notes: list[str] = []
    data = {"hubspot": {}, "salesforce": {}}
    present: dict[tuple[str, str], set[str]] = {}

    def read(system_name: str, object_: str, spec: dict) -> None:
        where = f"{system_name}/{spec['file']}"
        headers, rows = _rows(folder / system_name / spec["file"], where)
        by_header = {_squash(h): h for h in headers if h}
        columns = {f: next((by_header[_squash(n)] for n in names if _squash(n) in by_header), None)
                   for f, names in spec["columns"].items()}
        for f in REQUIRED[object_]:
            if not columns[f]:
                raise ExportError(f"{where}: no {f} column. Looked for: {', '.join(spec['columns'][f])}. "
                                  "Export it, or add your header to exports.json")
        present[system_name, object_] = {f for f, h in columns.items() if h}
        industries = {_squash(m[system_name]): k for k, m in mapping["industry"].items()}
        out, seen = [], set()
        for line, row in enumerate(rows, start=2):
            r = {}
            for f, header in columns.items():
                text, at = ((row.get(header) or "").strip() if header else ""), f"{where} row {line}, {header}"
                if not text:
                    r[f] = None
                elif f in ("id", "company"):
                    r[f] = _id(system_name, text) or None
                elif f in ("amount", "employees"):
                    r[f] = _number(text, at)
                elif f == "close_date":
                    r[f] = _date(text, at, dates)
                elif f == "stage":
                    r[f] = stages.get(_squash(text))
                    if not r[f]:
                        unknown_stages.add(text)
                elif f == "industry":
                    r[f] = industries.get(_squash(text))
                    if not r[f]:
                        unknown_industries.add(text)
                else:
                    r[f] = text
            if not any(r.values()):
                continue
            if not r["id"]:
                raise ExportError(f"{where} row {line}: no id (a report's total or footer line? delete it)")
            if r["id"] in seen:
                raise ExportError(f"{where} row {line}: id {r['id']} appears twice; export one row per record")
            seen.add(r["id"])
            out.append(r)
        data[system_name][object_] = out

    for object_ in REQUIRED:
        specs = {s: config["files"][s][object_] for s in data}
        missing = [f"{s}/{spec['file']}" for s, spec in specs.items() if not (folder / s / spec["file"]).is_file()]
        if missing and (object_ == "companies" or len(missing) == 1):
            raise ExportError(f"{object_}: missing {' and '.join(missing)} in {folder}")
        if missing:
            notes.append(f"No {object_} were exported, so none were checked.")
            continue
        for system_name, spec in specs.items():
            read(system_name, object_, spec)

    if unknown_stages:
        raise ExportError("Deal stages not in exports.json: " + ", ".join(sorted(unknown_stages))
                          + ". Put each under one of its six buckets, so open and closed deals are told apart")
    comparable = dict(ownership)
    for object_ in REQUIRED:
        comparable[object_] = dict(ownership[object_])
        if ("hubspot", object_) not in present:
            continue
        for f in ownership[object_]:
            lacking = [f"{s}/{config['files'][s][object_]['file']}" for s in data if f not in present[s, object_]]
            if lacking:
                del comparable[object_][f]
                notes.append(f"{object_} {f} not compared: no such column in {' or '.join(lacking)}.")
    if unknown_industries and comparable["companies"].pop("industry", None):
        some = sorted(unknown_industries)
        notes.append("companies industry not compared: mapping.json doesn't pair " + ", ".join(some[:5])
                     + (f" and {len(some) - 5} more" if len(some) > 5 else "") + ".")
    return Exports(Snapshot(**{s: System(**objects) for s, objects in data.items()}), comparable,
                   "hubspot_id" in present["salesforce", "companies"], notes)
