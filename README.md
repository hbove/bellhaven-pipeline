# Bellhaven pipeline

Sales Ops take-home: keep the Bellhaven Senior Living CRM in line with the public website.

Pipeline (built step by step):

1. **Scrape the website** - `scrape_website.py` (done)
2. **Pull CRM accounts and contacts** - `pull_crm.py` (read-only, done)
3. **Match and classify each location** - `match_locations.py` (proposes only, done)
4. **Review app** - `app.py` (approve / reject, the only thing that writes, done)
5. **Daily run** - `run_pipeline.py` + `schedule/` (done; schedule files are not switched on)

Judgment calls are tracked in `ASSUMPTIONS.md`.

## One-time setup (Terminal, from this folder)

```
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Each new Terminal window: `cd` here and `source .venv/bin/activate` again.

## Run order

```
python3 scrape_website.py                # public site, no token
export BELLHAVEN_TOKEN='your-token'      # once per Terminal window; never saved in the repo
python3 pull_crm.py                      # read-only
python3 match_locations.py               # proposes changes; writes nothing to the CRM
python3 app.py                           # review app, LIVE: open http://127.0.0.1:5051; approving writes to the CRM
python3 app.py --dry-run                 # practice mode: approving shows the request and writes nothing
```

## Step 1: scrape the website

Reads the community directory (all pages) plus the home and About pages, opens every community
page, and writes `data/website_locations.csv` and `.json` (name, street, city, state, zip,
care_offerings separated by `; `, phone, administrator, source_url).

It reads the home page too because a community can be linked there but missing from the directory
(Bellhaven Meadows of Findlay is). It compares the count it finds with the count the home page
claims and lists anything found outside the directory. Exits non-zero if a page could not be fetched.

## Step 2: pull the CRM (read-only)

Confirms the token with `GET /me`, then saves every account and contact to `data/crm_*.csv/.json`
and prints a profile (counts, parents, accounts with both revenue and AR). Each API call is logged
to `data/api_calls.log` (method, path, status only, never the token).

## Step 3: match and classify

Compares the website with the CRM and puts every location in one of five buckets:

| Bucket | Proposed action |
|---|---|
| Confident match | None |
| Match, Needs Update | Re-parent, rename, reactivate or fix the ZIP. If the account has revenue AND outstanding AR, the parent is not changed: a new account is created under Bellhaven and the old account's `chow_current_account` points to it |
| No CRM account yet | Create a new account under the Bellhaven parent |
| In CRM, gone from website | If another company's account is at the same address, the community was most likely sold: with revenue AND outstanding AR the account stays as is and `chow_current_account` points to the new owner's account; otherwise it is marked a duplicate of it. If nobody else is there, status Needs Review plus a note (never deleted) |
| Duplicate | Set `duplicate_of_account` on the losing copy and mark it Inactive |

Matching order: same street address (after normalizing "Blvd" = "Boulevard", "W" = "West"), then
same or very similar name plus the same city and state. Same city and ZIP alone is only a warning.

Output: `data/proposals.json` (evidence, exact API changes, a note for each) and `data/proposals.csv`.
Proposal IDs are stable (for example `fix:bellhaven-of-tiffin:<account id>`), so a re-run produces the
same IDs and the review step can skip items already decided. This step never writes to the CRM.

## Step 4: review app

`python3 app.py` starts a local page at http://127.0.0.1:5051. Each proposal shows its evidence and
the exact change. **Review and approve** opens a confirm page that re-reads the live CRM and shows
field by field what is there now and what it will become; the write happens only when you press
Approve there. Reject (with an optional reason) and Undo never touch the CRM.

- **Live by default.** Approving an item writes it to the CRM copy; nothing is written until you approve. `--dry-run` shows the exact requests and sends nothing.
- **Flagged items** (duplicate survivor unclear, revenue plus AR on a missing community, a low-confidence
  new account) need an extra tick-box. Duplicate pairs let you pick the surviving account first.
- **Guards at write time** (`writer.py`): the account must still match what was proposed (otherwise
  blocked, nothing written); the billing rule is re-checked; only whitelisted fields and valid statuses
  are sent; a new account is refused if one with the same name already exists in that city; creates are
  never auto-retried; a CHOW remembers the new account's id so a retry finishes the link without
  creating a second account; every change is re-read from the CRM afterwards.
- **Decisions** are saved in `data/decisions.json` and every event in `data/audit_log.jsonl`. Applied and
  rejected items stay hidden on later runs; a rejected item comes back only if its facts change.

## Step 5: daily run and schedule

`python3 run_pipeline.py` runs the whole read-only chain once: scrape the website, pull the CRM, match,
and print what is new since the last run. It never writes to the CRM; only an Approve in the review app does.

Schedule configuration (neither is switched on):
- `schedule/crontab.txt`: the cron line for the reviewer's Mac (daily at 06:30; token read from the macOS
  Keychain). Install with `crontab -e` only if you want it to run on its own.
- `schedule/github-actions-daily.yml`: the same job on GitHub Actions (copy it to `.github/workflows/daily.yml` when the repo goes on GitHub). The `schedule:` trigger is commented out,
  so it only runs from the "Run workflow" button until someone turns it on.

Cron is the one I'd run today, because the daily job and the review app share one `data/decisions.json`
on the same machine. In production I would move to the Actions workflow and keep decisions somewhere
shared (committed to the repo or a small database).

Why a re-run never re-proposes a decided item:
1. Approved changes are in the CRM itself, so the next run sees corrected data (resolved duplicates,
   CHOW-linked old accounts and accounts already in Needs Review are skipped).
2. `data/decisions.json` keys every approval and rejection by a stable proposal id. Rejected items stay
   hidden unless their facts change.
3. If the website or the CRM cannot be read completely (fetch errors, fewer communities than the home page
   states, a sudden drop of more than 20%), the run stops before matching and keeps the last good data.
4. A lock file prevents overlapping runs. Exit codes: 0 ok, 2 stopped by a safety check, 3 already running.

Each run writes `data/runs/YYYY-MM-DD.json` with its counts and status.

## Tests (no internet needed)

```
python3 -m unittest -v
```
