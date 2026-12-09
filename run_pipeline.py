#!/usr/bin/env python3
"""Daily pipeline: scrape the Bellhaven website, pull the CRM, match, and report what is new.

    python3 run_pipeline.py

This is the job the schedule runs (see schedule/crontab.txt and .github/workflows/daily.yml).
It only READS the website and the CRM and writes files in data/. It never writes to the CRM:
changes reach the CRM only when a person approves them in the review app (app.py).

Re-runs are safe:
  1. Approved changes are in the CRM itself, so the next run sees corrected data and proposes nothing
     for them (resolved duplicates, CHOW-linked old accounts and accounts already in Needs Review are skipped).
  2. data/decisions.json remembers every approval and rejection by a stable proposal id, so decided
     items stay out of the review queue. A rejected item comes back only if its facts change.
  3. If the website or the CRM cannot be read completely, the run stops before matching and keeps the
     last good data, so an outage can never turn into "every community is gone from the website".
  4. A lock file stops two runs from overlapping.

Exit codes: 0 = ok, 2 = stopped by a safety check (nothing changed), 3 = another run is in progress.
"""
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import decisions
import match_locations as ml
import pull_crm
import scrape_website

DATA_DIR = Path(__file__).resolve().parent / "data"
LOCK_NAME = ".pipeline.lock"
STALE_LOCK_SECONDS = 2 * 60 * 60   # a lock older than this is left over from a crashed run
MAX_SITE_DROP = 0.2                # stop if the website suddenly shows >20% fewer communities than last run


class Stop(Exception):
    """A safety check failed. Nothing downstream ran and the previous data files are untouched."""


class Lock:
    def __init__(self, directory):
        self.path = Path(directory) / LOCK_NAME

    def __enter__(self):
        self.path.parent.mkdir(exist_ok=True)
        if self.path.exists() and time.time() - self.path.stat().st_mtime > STALE_LOCK_SECONDS:
            self.path.unlink()
        try:
            handle = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise Locked(f"Another pipeline run is in progress ({self.path} exists).") from None
        os.write(handle, str(os.getpid()).encode())
        os.close(handle)
        return self

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)


class Locked(Exception):
    pass


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def previous_website_count(directory):
    try:
        return len(ml.read_rows("website_locations.csv", directory))
    except FileNotFoundError:
        return None


def previous_proposal_ids(directory):
    try:
        with open(Path(directory) / "proposals.json", encoding="utf-8") as handle:
            return {p["proposal_id"] for p in json.load(handle)["proposals"]}
    except (FileNotFoundError, KeyError, ValueError):
        return set()


def step_scrape(directory, scrape_fn):
    try:
        rows, page_count, problems, failures, notes = scrape_fn()
    except Exception as error:  # e.g. the directory page itself cannot be fetched
        raise Stop(f"Website: could not be read ({error})") from error
    if failures:
        raise Stop(f"Website: {len(failures)} page(s) could not be fetched, e.g. {failures[0]}")
    if not rows:
        raise Stop("Website: no communities found")
    stated = notes.get("stated_count")
    if stated and len(rows) < stated:
        raise Stop(f"Website: found {len(rows)} communities but the home page says {stated}")
    before = previous_website_count(directory)
    if before and len(rows) < before * (1 - MAX_SITE_DROP):
        raise Stop(f"Website: {len(rows)} communities, down from {before} last run. Looks like a partial outage")
    scrape_website.write_outputs(rows, page_count, notes, directory)  # only written once every check passed
    return {"communities": len(rows), "stated": stated, "problems": len(problems)}


def step_pull(directory, client):
    try:
        accounts, contacts = client.list_all("/accounts"), client.list_all("/contacts")
    except Exception as error:  # ApiError, network errors, missing token...
        raise Stop(f"CRM: could not read accounts and contacts ({error})") from error
    if not accounts:
        raise Stop("CRM: zero accounts returned")
    pull_crm.write_table(accounts, "crm_accounts", directory)  # read-only pull; files written after both succeed
    pull_crm.write_table(contacts, "crm_contacts", directory)
    return {"accounts": len(accounts), "contacts": len(contacts)}


def step_match(directory, seen_before):
    store = decisions.DecisionStore(directory)
    proposals, diagnostics = ml.build_proposals(ml.read_rows("website_locations.csv", directory),
                                                ml.read_rows("crm_accounts.csv", directory),
                                                ml.read_rows("crm_contacts.csv", directory), store.overrides())
    decisions.annotate(proposals, store)
    counts = ml.write_outputs(proposals, diagnostics, directory)
    waiting = [p for p in proposals if decisions.needs_review(p)]
    return {
        "buckets": counts,
        "to_review": len(waiting),
        "new_today": sorted(p["proposal_id"] for p in waiting if p["proposal_id"] not in seen_before),
        "changed_since_rejected": sorted(p["proposal_id"] for p in proposals if p["decision_state"] == "changed"),
        "already_decided": sum(1 for p in proposals if p["action_required"]
                               and p["decision_state"] in ("applied", "rejected")),
    }, waiting


def run(directory=DATA_DIR, client=None, scrape_fn=None):
    """Run every step once. Returns (exit_code, summary). Sends no writes to the CRM."""
    directory = Path(directory)
    summary = {"started": now(), "status": "ok"}
    try:
        with Lock(directory):
            seen_before = previous_proposal_ids(directory)
            summary["website"] = step_scrape(directory, scrape_fn or scrape_website.scrape)
            summary["crm"] = step_pull(directory, client)
            summary["proposals"], waiting = step_match(directory, seen_before)
            code = 0
    except Locked as error:
        summary.update(status="skipped", reason=str(error))
        return 3, summary
    except Stop as error:
        summary.update(status="stopped", reason=str(error))
        code, waiting = 2, []
    summary["finished"] = now()
    runs = directory / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    with open(runs / f"{summary['started'][:10]}.json", "w", encoding="utf-8") as handle:
        json.dump(summary, handle, indent=2)
    summary["_waiting"] = waiting
    return code, summary


def report(code, summary):
    print(f"Bellhaven daily pipeline  {summary['started']}")
    if code == 3:
        print(f"SKIPPED: {summary['reason']}")
        return
    if code == 2:
        print(f"STOPPED, nothing changed: {summary['reason']}")
        print("The previous data and proposals were kept. Fix the cause and run again.")
        return
    site, crm, props = summary["website"], summary["crm"], summary["proposals"]
    stated = f" (home page says {site['stated']})" if site["stated"] else ""
    print(f"Website: {site['communities']} communities{stated}")
    print(f"CRM:     {crm['accounts']} accounts, {crm['contacts']} contacts (read only)")
    print(f"Review queue: {props['to_review']} to review, {len(props['new_today'])} new since the last run, "
          f"{props['already_decided']} already decided (not proposed again), "
          f"{len(props['changed_since_rejected'])} changed since you rejected them")
    for p in summary["_waiting"]:
        if p["proposal_id"] in props["new_today"] or p["decision_state"] == "changed":
            tag = "NEW" if p["proposal_id"] in props["new_today"] else "CHANGED"
            print(f"  [{tag}] {p['bucket']}: {p['location'] or p['account_name']}")
    print("Nothing was written to the CRM. Open the review app (python3 app.py) to approve or reject.")


def main():
    from api_client import CRMClient
    try:
        client = CRMClient()
    except SystemExit as error:  # missing token
        print(f"STOPPED, nothing changed: {error}")
        return 2
    code, summary = run(DATA_DIR, client)
    report(code, summary)
    return code


if __name__ == "__main__":
    sys.exit(main())
