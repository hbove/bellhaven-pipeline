# Bellhaven pipeline

Keeps Bellhaven Senior Living's CRM accounts in line with its public website. It scrapes every community, matches
each one to the CRM and proposes fixes. Nothing is written to the CRM until a reviewer approves it.

## Setup

```
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export BELLHAVEN_TOKEN='your-token'    # per Terminal window; never stored in the repo
```

## Usage

```
python3 run_pipeline.py     # daily job: scrape, pull CRM, match, report what's new (read only)
python3 app.py              # review app at http://127.0.0.1:5051; approving writes to the CRM
python3 app.py --dry-run    # approving shows the request and sends nothing
python3 -m unittest         # 88 tests, no internet needed
```

## How it works

1. **Scrape** (`scrape_website.py`): every community page, linked from the directory or the home page, checked
   against the home page's stated count (35 of 35).
2. **Match** (`match_locations.py`): street address and ZIP first, then name plus city. Each location gets a bucket:

   | Bucket | Proposed change |
   |---|---|
   | Confident match | None |
   | Match, Needs Update | Move under Bellhaven, rename, fix ZIP or reactivate |
   | No CRM account yet | Create it under Bellhaven |
   | In CRM, gone from website | Sold (another company's account at the same address): link to it. Otherwise: Needs Review |
   | Duplicate | Mark the extra copy `duplicate_of_account` + Inactive (no merge in the API) |

3. **Review** (`app.py`): each change with its evidence. Approve or reject from the queue or the account page.
   `writer.py` is the only code that writes: it re-checks the live account first, blocks the write if anything
   changed, never retries a create, and verifies every write afterwards.
4. **Daily run** (`run_pipeline.py`): read only. A re-run never re-proposes a decided item. Approved fixes are in the
   CRM, and `data/decisions.json` remembers approvals and rejections (a rejection returns only if its facts change).
   If the site or CRM can't be read completely, the run stops and keeps the last good data.

## Key rules

- **Billing SOP:** an account with lifetime revenue AND outstanding AR never changes parent. A new account is
  created under the right parent, or the buyer's existing account is used, and the old account keeps its
  parent with `chow_current_account` pointing to it (Marietta, Tiffin, Sandusky). Otherwise the account moves directly (Lima, Findlay).
- **Duplicates:** keep the record under Bellhaven, which likely acquired the community; else one with no parent.
- **No parent is normal:** about 60% of LTC facilities have one. Only communities on the Bellhaven site are moved.
- **Notes:** every change writes a short reason, except on the old Marietta and Tiffin accounts.

## Schedule

- `schedule/crontab.txt`: the schedule I'd use. It runs `run_pipeline.py` daily at 06:30 on the reviewer's Mac,
  sharing `data/decisions.json` with the review app. Not installed; the one-line install is in the file.
- `.github/workflows/daily.yml`: the same job on GitHub Actions, manual run only. To run it in the cloud instead,
  uncomment its schedule and move decisions to shared storage.

Run data is in `data/`: the latest scrape, CRM pull and proposals, plus `decisions.json`, `audit_log.jsonl` and
`runs/`.
