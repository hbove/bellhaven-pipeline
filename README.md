# Bellhaven pipeline

Keeps the Bellhaven Senior Living accounts in the CRM in line with Bellhaven's public website. It scrapes every
community, matches each one to the CRM, and proposes fixes. A reviewer approves or rejects each proposal in a
local app, and only approved changes are written back through the CRM API.

## Setup

```
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export BELLHAVEN_TOKEN='your-token'    # each Terminal window; never saved in the repo
```

## Run

```
python3 run_pipeline.py      # daily job: scrape, pull CRM, match, report what's new. Writes nothing to the CRM
python3 app.py               # review app at http://127.0.0.1:5051. Approving writes to the CRM
python3 app.py --dry-run     # practice mode: approving shows the request and sends nothing
python3 -m unittest          # 88 tests, no internet needed
```

The steps can also be run one at a time: `scrape_website.py`, `pull_crm.py`, `match_locations.py`.

## How it works

**1. Scrape** (`scrape_website.py`). Reads every page of the community directory plus the home and About pages,
opens each community page and saves name, street, city, state, ZIP, care offerings, phone, administrator and link
to `data/website_locations.csv`. It checks its count against the number the home page states: 35 of 35. Bellhaven
Meadows of Findlay is linked only from the home page, not the directory.

**2. Match** (`match_locations.py`). Matches on street address and ZIP first (after normalizing "Rd" = "Road",
"W" = "West"), then on name plus city and state. Same city and ZIP alone is only a warning. Every location lands
in one bucket:

| Bucket | Proposed change |
|---|---|
| Confident match | None |
| Match, Needs Update | Move under Bellhaven, rename to the website name, fix the ZIP, or reactivate |
| No CRM account yet | Create the account under Bellhaven |
| In CRM, gone from website | If another company's account is at the same address, the community was sold: link it (see billing rule). Otherwise status Needs Review with a note. Nothing is deleted |
| Duplicate | Set `duplicate_of_account` on the extra copy and mark it Inactive (the API has no merge) |

Key rules:
- **Billing SOP.** Before any parent change: if the account has lifetime revenue AND outstanding AR, its parent
  is not changed. A new account is created under the right parent and the old account gets only
  `chow_current_account` (Marietta, Tiffin). For a sale where the buyer's account already exists, the old account
  points to it (Sandusky to Millstone Care of Sandusky). Otherwise the account is moved directly (Lima, Findlay).
  The rule is checked again at the moment of writing.
- **Which duplicate is kept.** The record under Bellhaven Senior Living, which most likely acquired the community.
  Failing that, a record with no parent beats one under another company.
- **A blank parent is normal.** About 60% of LTC facilities have a parent company, so many don't. Only communities
  the Bellhaven website lists are moved under Bellhaven.
- **Notes.** Every change writes a short note saying why, except on the old Marietta and Tiffin accounts, which
  are left exactly as they were apart from `chow_current_account`.

Proposals are saved to `data/proposals.json` with their evidence and the exact API change. Each has a stable id,
for example `fix:bellhaven-of-tiffin:<account id>`.

**3. Review** (`app.py`, `writer.py`, `decisions.py`). The queue lists every proposed change with its supporting
evidence. Approve or reject from the Status dropdown, or open an account to see its current CRM record, the
proposed record with changed fields highlighted, and why. Only an approval writes, and `writer.py` is the only code
that writes. Before writing it:
- re-reads the account and blocks the write if it changed since the proposal;
- re-checks the billing rule and sends only allowed fields and valid statuses;
- refuses a new account if one with the same name already exists in that city under the same parent;
- never retries a create, and reads every change back afterwards to verify it.

A create plus link (CHOW) saves the new account's id first, so a retry finishes the link without creating a second
account. Items that need a judgment call open the detail page with a confirm tick-box instead of writing straight
from the list.

**4. Daily run** (`run_pipeline.py`). Scrape, pull and match in one read-only run, then report what's new since the
last run. A re-run never re-proposes a decided item:
- Approved fixes are in the CRM, so the next run sees corrected data. This holds even if `data/decisions.json` is lost.
- `data/decisions.json` records every approval and rejection by proposal id. A rejected item returns only if its
  facts change.
- If the website or the CRM can't be read completely (a page fails, fewer communities than the home page states,
  or a drop of more than 20%), the run stops and keeps the last good data.
- A lock file prevents overlapping runs. Exit codes: 0 ok, 2 stopped by a safety check, 3 already running.

Schedule configuration (neither is switched on):
- `schedule/crontab.txt`: daily at 06:30 on the reviewer's Mac, token from the macOS Keychain. This is the one to
  run today, because the daily job and the review app share one `data/decisions.json`.
- `.github/workflows/daily.yml`: the same job on GitHub Actions, manual "Run workflow" only. In production I'd move
  here and keep decisions somewhere shared (committed to the repo or a small database).

## Files in `data/`

| File | What it is |
|---|---|
| `website_locations.*` | Latest scrape |
| `crm_accounts.*`, `crm_contacts.*` | Latest CRM pull |
| `proposals.*` | Latest proposals with evidence |
| `decisions.json`, `audit_log.jsonl` | Every approval and rejection, and every event |
| `runs/` | One summary per daily run |
| `api_calls.log` | Method, path and status of each API call (never the token; not committed) |
