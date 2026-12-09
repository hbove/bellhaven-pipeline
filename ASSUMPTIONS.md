# Assumptions log

Running list of judgment calls. Each one says why we assumed it, how we check it, and its status.
Statuses: **Open** (not checked yet), **Confirmed** (data supports it), **Changed** (data disagreed, so we changed course), **Needs decision** (a human has to choose).
This feeds the writeup. Update it as the data comes in.

Last updated after the first CRM pull (121 accounts, 67 contacts) and a first look at the data.

## About the data

| # | Assumption | Why | How we check | Status |
|---|---|---|---|---|
| A1 | The website is the source of truth for which locations exist and where | The assignment frames the CRM as the thing to correct | Re-read the brief; compare counts | Open |
| A2 | The home page's "35 communities" is right and the directory's 34 is incomplete | Bellhaven Meadows of Findlay has a page linked from the home page but is not listed in the directory. It is also in the CRM | The scraper now reads the home and About pages and compares against the stated count | **Changed** (was: 35 is stale). Re-run the scraper to confirm it finds 35 |
| A3 | Website care labels map to CRM care types: Memory Support = Memory Care; Short-Term Rehabilitation & Nursing = Skilled Nursing | Same services, different wording | On every exact name+city match the care types agree under this mapping (0 mismatches) | **Confirmed** |
| A4 | Location identity = address (street + ZIP) first, then city + state, and name last | Names often differ between site and CRM; the same street shows up under different names and parents | Count matches by address vs by name | **Changed** from "city + state + street/ZIP" to address-first |
| A5 | Street comparison must normalize abbreviations before comparing | 15 name+city matches look like street mismatches only because of "Blvd" vs "Boulevard", "Ln" vs "Lane", "W" vs "West" | Normalize suffixes and directions, then recount | **Confirmed** |
| A6 | A CRM billing street of "PO Box ..." cannot be compared to a physical address; fall back to ZIP + city + name | One matched account has "PO Box 517" as its street | List PO Box accounts | Open |
| A7 | A ZIP that differs by transposed digits (Portsmouth: CRM 45626, website 45662) is a data-quality flag, not a different location | Street and city match exactly | Review as a flagged field fix, low priority | Needs decision |
| A8 | Not every account needs a parent: roughly 60% of LTC facilities belong to a larger parent company, so a facility with no parent is normal. The matcher never proposes a parent just because one is missing; it only re-parents a community that the Bellhaven website lists, and only flags missing-from-website accounts that are already under Bellhaven | Stated by Clipboard | No rule fires on a blank parent by itself | **Confirmed** |

## About matching

| # | Assumption | Why | How we check | Status |
|---|---|---|---|---|
| M1 | A name-only match is never "confident"; it needs agreement on address or on city + state | Two facilities can have similar names in different towns | Review every name-only match by hand | Open |
| M2 | A close-but-not-exact match goes to review with its reason shown, never auto-fixed | A wrong guess costs more than a flag | Count near-misses after the first run | Open |
| M3 | Accounts under other companies that share a website location's street address (after normalizing) and city or ZIP are the same facility under an outdated name and wrong parent. If two or more accounts share one address they are duplicates of each other | Seen in Kettering, Chagrin Falls, Chesterton, Zanesville, Willow Creek, Port Clinton, Erie, Monroe | Review the evidence for each in the review app. Monroe has three accounts at one address | Open |
| M4 | Accounts in the same city and ZIP but with a different street and a different name are NOT matched. They are listed as a warning on the proposal | Competitors can share a town. Matching them wrongly would hide a missing account or create a false duplicate | Union Square (Newark, OH) is the one case where a Bellhaven location has only this kind of candidate; it is flagged for a decision | **Needs decision** |
| M5 | An Inactive account that still appears on the website is "Match, Needs Update" (reactivate), not "gone from website" | The site shows it as a live location | Check Inactive accounts against the site | Open |
| M6 | The Aspen Court accounts (no parent) are not Bellhaven and are left alone unless the website lists them | No match on the website | Confirmed once matching runs | Open |
| M7 | Name differences that disappear after normalizing (case, punctuation, "of/at/the", Rehab = Rehabilitation, Centre = Center, Healthcare = Health Care) are formatting, not outdated names, so those accounts count as confident matches and are not renamed | Without this, "Bellhaven at Sycamore Ridge" vs "Bellhaven of Sycamore Ridge" would look like a rename | Spot-check the 21 confident matches for names that should have been flagged | Open |
| M8 | Matching never uses care type: care labels are compared only as a sanity check and are never changed | Care types agree on every exact match | Look for care mismatches in the evidence lines | Confirmed |

## About changes

| # | Assumption | Why | How we check | Status |
|---|---|---|---|---|
| C1 | Billing rule is applied before every re-parent: revenue AND outstanding AR > 0 means create a new account and set `chow_current_account` on the old one; otherwise move the existing account | Stated in the assignment's SOP | 11 accounts have both revenue and AR; of those, Marietta and Tiffin sit under the wrong parent | Open |
| C2 | Duplicates: set `duplicate_of_account` on each extra copy to the kept account's `account_id` and mark it Inactive (the CRM has no merge). The kept record is the one under Bellhaven Senior Living, since Bellhaven most likely acquired these communities and the copies under other companies are leftovers; if none is under Bellhaven, a record with no parent beats one under another company (and is the one moved under Bellhaven). Then billing history, Active, name, contacts, and the street written exactly as on the website. A losing copy with billing history still needs a person to confirm | Mechanics given by the brief; survivor rule agreed with Hayden | Checked all six pairs in the CRM by city search (Monroe has three records) | **Confirmed**: all six resolve automatically; Owosso's two identical records are split by the website's address spelling |
| C3 | CRM accounts under the Bellhaven parent that are gone from the website are not deleted (no delete exists). Default is status Needs Review plus a note explaining why; Inactive only when the evidence is clear | The brief names Needs Review as a valid status and says to explain choices in the note and writeup | Three candidates so far: Alliance, Coldwater, Sandusky. Sandusky has revenue and AR, so it stays Needs Review | **Changed** (was Inactive-only); reviewer can override |
| C4 | Nothing writes to the CRM without an approval recorded first | Stated in the assignment | Test: run with no approvals and confirm zero writes | Open |
| C5 | Each proposal has a stable ID built from the location and the type of change, so re-runs skip decided items | Required for safe daily runs | Run twice and compare | Open |
| C6 | The `note` field is blank on all 121 accounts, so every change we propose writes a short reason into it (what changed and why) | The brief says to use status and the note field to express findings | Confirm blank in the data; confirm notes are written on approval | **Confirmed** (blank); use is Open |
| C7 | When a billing-rule account is handled with a new account (Marietta, Tiffin), the old account gets ONLY `chow_current_account`: no note, status or parent change | The brief says to leave the existing account exactly as is | Test asserts the old account's update contains only that field | Confirmed |
| C8 | A Bellhaven account that is gone from the website, with exactly one active account from another company at the same street and ZIP, was sold (CHOW out). With revenue AND outstanding AR it stays as is (parent and status unchanged) and `chow_current_account` points to the new owner's existing account; without both, it is a duplicate of that account and set Inactive. No one else at the address, or two or more possible new owners: Needs Review for a person | Brief's CHOW and duplicate rules | Bellhaven of Sandusky: Millstone Care of Sandusky (Millstone Health Partners, its only facility) is at 2715 Columbus Ave; $130,000 revenue and $5,200 AR, so CHOW link | **Confirmed** on the CRM data; the sale itself is inferred |

## About the API

| # | Assumption | Why | How we check | Status |
|---|---|---|---|---|
| P1 | Response shapes are undocumented, so the code accepts a bare list or a wrapped one and the pull prints what it finds | The OpenAPI spec has no response schemas | First pull | **Confirmed**: list endpoints return all records; ids are named `account_id` / `contact_id`, not `id` |
| P2 | Page size 50 works and paging ends when a page returns nothing new | Spec says default 50 | Pulled 121 accounts, matching the CRM browser | **Confirmed** |
| P3 | `PATCH /accounts/{id}` takes a JSON body of just the changed fields, and `POST /accounts` takes the new account's fields and returns its `account_id` | The OpenAPI spec lists the routes but no request bodies | Dry run first; the first live approval is a single low-risk change (a ZIP fix) and the writer re-reads the account to verify it | **Unverified** until the first live write |
| P4 | The write never auto-retries a POST (a repeat could create a second account); GET and PATCH retry on 429/5xx | A repeated PATCH is harmless, a repeated POST is not | Test with a failing fake CRM | **Confirmed** (tests) |
| P5 | If a create succeeds but the reply has no id, the write stops and asks you to refresh and check | Guessing could leave a duplicate or a dangling link | Tests | **Confirmed** (tests) |

## About re-runs and approvals

| # | Assumption | Why | How we check | Status |
|---|---|---|---|---|
| R1 | Nothing writes to the CRM except an Approve press in the review app; the daily job only scrapes, pulls and proposes | Brief: nothing writes without approval | Tests: GET pages and refresh send zero writes; dry run sends zero writes | **Confirmed** (tests) |
| R2 | Already-decided items are not proposed again, in two layers: the matcher leaves out accounts already resolved (a duplicate marked Inactive, an old account with `chow_current_account`), and the decision store hides applied/rejected proposals | One layer alone can fail if the data shifts | Tests with applied and rejected items | **Confirmed** (tests) |
| R3 | A rejected proposal comes back only if its content changes (fingerprint), for example the account's facts changed | A decision about old facts should not silence new facts | Tests | **Confirmed** (tests) |
| R4 | At approval the live CRM is re-read; if the account no longer matches what was proposed, the write is blocked | The CRM may have changed since the daily run | Tests with a drifted account | **Confirmed** (tests) |
| R5 | A daily run that cannot read the website or the CRM completely must not propose anything: an outage would otherwise look like "every community is gone". The run stops if any page fails, if it finds fewer communities than the home page states, or if the count drops more than 20% from the last run, and it keeps the last good files | Safety over freshness | Tests simulate a half-loaded site, a site that is down and a CRM that rejects the token | **Confirmed** (tests) |
| R6 | Schedule: cron on the reviewer's Mac is the one to run today (shares decisions.json with the review app); the GitHub Actions workflow is included but manual-only. Neither is switched on | Brief asks for the configuration, not a live schedule | Files in schedule/ and .github/workflows/ | **Decided** |
