#!/usr/bin/env python3
"""Step 2a of the Bellhaven pipeline: read everything from the CRM (read-only).

What it does
  1. Calls GET /me to confirm the token works.
  2. Pulls every account and every contact, page by page.
  3. Saves raw JSON (exactly what the API returned) and a flat CSV for each.
  4. Prints a profile: counts, field names, statuses, parents, and the revenue / AR
     combinations that decide how re-parenting must be handled.

It never writes to the CRM. Safe to re-run.

Usage:
  export BELLHAVEN_TOKEN='your-token'     # once per Terminal window
  python3 pull_crm.py
"""
import csv
import json
import sys
from collections import Counter
from pathlib import Path

from api_client import ApiError, CRMClient

OUT_DIR = Path(__file__).resolve().parent / "data"


def write_table(records, stem, directory=None):
    """Save raw JSON plus a flat CSV (nested values are stored as JSON text)."""
    out_dir = Path(directory) if directory else OUT_DIR
    out_dir.mkdir(exist_ok=True)
    with open(out_dir / f"{stem}.json", "w", encoding="utf-8") as handle:
        json.dump(records, handle, indent=2, ensure_ascii=False)
    columns = []
    for record in records:
        for key in record:
            if key not in columns:
                columns.append(key)
    with open(out_dir / f"{stem}.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        for record in records:
            writer.writerow([
                json.dumps(value) if isinstance(value, (dict, list)) else value
                for value in (record.get(column) for column in columns)
            ])
    return columns


def refresh(client, directory=None):
    """Pull every account and contact again and save the files. Read-only. Used by main() and the review app."""
    accounts = client.list_all("/accounts")
    contacts = client.list_all("/contacts")
    write_table(accounts, "crm_accounts", directory)
    write_table(contacts, "crm_contacts", directory)
    return accounts, contacts


def number(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def profile_accounts(accounts, columns):
    print(f"\nAccount fields: {', '.join(columns)}")
    if "status" in columns:
        print("Status counts:  " + ", ".join(f"{k}={v}" for k, v in
              Counter(a.get("status") for a in accounts).most_common()))
    if "parent_id" in columns:
        names = {a.get("account_id") or a.get("id"): a.get("name") for a in accounts}
        parents = Counter(a.get("parent_id") for a in accounts)
        print("Accounts per parent (blank parent = no parent, which includes the parents themselves):")
        for parent_id, count in parents.most_common():
            label = names.get(parent_id, parent_id) if parent_id else "(no parent)"
            print(f"  {count:4d}  {label}")
    if {"lifetime_revenue", "outstanding_ar"} <= set(columns):
        both = sum(1 for a in accounts
                   if number(a.get("lifetime_revenue")) > 0 and number(a.get("outstanding_ar")) > 0)
        print(f"Accounts with revenue AND outstanding AR (cannot be re-parented directly): {both}")
    if "name" in columns:
        names = Counter((a.get("name") or "").strip().lower() for a in accounts)
        repeats = [n for n, c in names.items() if c > 1]
        print(f"Exact-name repeats: {len(repeats)}" + (f"  ->  {', '.join(repeats)}" if repeats else ""))


def main():
    client = CRMClient()
    try:
        print("Checking token with GET /me ...")
        print(f"  /me says: {json.dumps(client.get('/me'))[:300]}")
        accounts = client.list_all("/accounts")
        contacts = client.list_all("/contacts")
    except ApiError as error:
        print(f"\nStopped: {error}")
        return 1

    account_columns = write_table(accounts, "crm_accounts")
    contact_columns = write_table(contacts, "crm_contacts")
    print(f"\nAccounts pulled: {len(accounts)}   (the CRM browser showed 121)")
    print(f"Contacts pulled: {len(contacts)}")
    profile_accounts(accounts, account_columns)
    print(f"\nContact fields: {', '.join(contact_columns)}")
    print(f"\nWrote files in {OUT_DIR}: crm_accounts.csv/.json, crm_contacts.csv/.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
