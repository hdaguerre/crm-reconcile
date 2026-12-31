"""Writes a snapshot as the CSV files a person would export from each system, with those systems' own headers."""
import csv
from pathlib import Path

from crm_reconcile.engine import Snapshot

HUBSPOT = {
    "companies.csv": ("companies", {"Record ID": "id", "Company name": "name", "Company Domain Name": "domain",
                                    "Phone Number": "phone", "City": "city", "Industry": "industry",
                                    "Number of Employees": "employees"}),
    "contacts.csv": ("contacts", {"Record ID": "id", "First Name": "first_name", "Last Name": "last_name",
                                  "Email": "email", "Phone Number": "phone", "Job Title": "title",
                                  "Associated Company IDs": "company"}),
    "deals.csv": ("deals", {"Record ID": "id", "Deal Name": "name", "Deal Stage": "stage", "Close Date": "close_date",
                            "Amount": "amount", "Associated Company IDs": "company"}),
}
SALESFORCE = {
    "accounts.csv": ("companies", {"Id": "id", "Name": "name", "Website": "domain", "Phone": "phone",
                                   "BillingCity": "city", "Industry": "industry", "NumberOfEmployees": "employees"}),
    "contacts.csv": ("contacts", {"Id": "id", "FirstName": "first_name", "LastName": "last_name", "Email": "email",
                                  "Phone": "phone", "Title": "title", "AccountId": "company"}),
    "opportunities.csv": ("deals", {"Id": "id", "Name": "name", "StageName": "stage", "CloseDate": "close_date",
                                    "Amount": "amount", "AccountId": "company"}),
}
HUBSPOT_STAGE = {"prospecting": "Appointment Scheduled", "qualification": "Qualified To Buy",
                 "proposal": "Presentation Scheduled", "negotiation": "Contract Sent", "closed_won": "Closed Won",
                 "closed_lost": "Closed Lost"}


def write_exports(snap: Snapshot, folder: Path, mapping: dict) -> Path:
    for system_name, files in (("hubspot", HUBSPOT), ("salesforce", SALESFORCE)):
        (folder / system_name).mkdir(parents=True, exist_ok=True)
        for filename, (object_, columns) in files.items():
            with open(folder / system_name / filename, "w", newline="", encoding="utf-8") as f:
                out = csv.writer(f, lineterminator="\n")
                out.writerow(columns)
                for r in getattr(getattr(snap, system_name), object_):
                    out.writerow([_cell(system_name, field, r.get(field), mapping) for field in columns.values()])
    return folder


def _cell(system_name: str, field: str, value, mapping: dict):
    if value is None:
        return ""
    if field == "industry":
        label = mapping["industry"][value][system_name]
        return label.replace("_", " ").title() if system_name == "hubspot" else label  # exports show the label
    if field == "stage":
        return HUBSPOT_STAGE[value] if system_name == "hubspot" else mapping["deal_stage"][value]["salesforce"]
    if field == "close_date" and system_name == "hubspot":
        return f"{value} 12:00"
    return value
