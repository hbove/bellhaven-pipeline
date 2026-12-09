"""The ONLY code in this project that writes to the CRM.

It is called from exactly one place: the review app, after a person clicks Approve.
Nothing in scraping, pulling or matching imports this module.

What it enforces on every write (not just when the proposal was made):
  1. Dry run by default: it reports the requests it WOULD send and sends none.
  2. Drift check: the live account is re-read first. If any field we plan to change is no longer
     what the proposal saw, the write is blocked.
  3. Billing rule: a parent change is refused for any account with revenue AND outstanding AR.
  4. Allowed fields only, valid status values only, no deletes (the API has none anyway).
  5. Creating an account is refused if a same-named account already exists in that city under Bellhaven.
  6. A new-account case (CHOW) is two steps: create, then point the old account at it. The new
     account's id is saved after step 1, so a retry resumes at step 2 and never creates a second account.
  7. After writing, every changed account is re-read and compared with what we meant to write.
"""

UPDATE_FIELDS = {"parent_id", "name", "status", "billing_zip", "note", "duplicate_of_account",
                 "chow_current_account"}
CREATE_FIELDS = {"name", "parent_id", "billing_street", "billing_city", "billing_state", "billing_zip",
                 "care_type", "phone", "status", "note"}
VALID_STATUS = {"Active", "Inactive", "Needs Review"}
NEW_ACCOUNT_LABEL = "(id of the new account)"


class WriteBlocked(Exception):
    """A safety check refused the write. Nothing was sent."""


class WriteFailed(Exception):
    """The API refused or failed partway. `refs` holds any account already created."""

    def __init__(self, message, refs=None):
        super().__init__(message)
        self.refs = refs or {}


# --------------------------------------------------------------------------- helpers
def text(value):
    return "" if value is None else str(value)


def number(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def extract_id(response):
    """Find the new account's id in the API's reply, wherever it sits."""
    if isinstance(response, dict):
        for key in ("account_id", "id"):
            if response.get(key):
                return response[key]
        for value in response.values():
            if isinstance(value, dict) and extract_id(value):
                return extract_id(value)
    return None


def resolve(fields, refs):
    """Swap '@new_account' placeholders for the real id once it exists."""
    return {key: (refs.get(value[1:], value) if isinstance(value, str) and value.startswith("@") else value)
            for key, value in fields.items()}


def show(value):
    return NEW_ACCOUNT_LABEL if isinstance(value, str) and value.startswith("@") else value


# --------------------------------------------------------------------------- safety checks
def check_fields(fields, allowed):
    extra = set(fields) - allowed
    if extra:
        raise WriteBlocked(f"Field(s) not allowed to be written: {', '.join(sorted(extra))}")
    if "status" in fields and fields["status"] not in VALID_STATUS:
        raise WriteBlocked(f"'{fields['status']}' is not a valid status (use Active, Inactive or Needs Review)")


def check_update(change, live):
    check_fields(change["fields"], UPDATE_FIELDS)
    for key, expected in change.get("before", {}).items():
        if text(live.get(key)) != text(expected):
            raise WriteBlocked(
                f"The CRM changed since this proposal was made: '{key}' on {live.get('name')} was "
                f"'{text(expected)}' and is now '{text(live.get(key))}'. Re-run the matching.")
    fields = change["fields"]
    if "parent_id" in fields and text(fields["parent_id"]) != text(live.get("parent_id")):
        if number(live.get("lifetime_revenue")) > 0 and number(live.get("outstanding_ar")) > 0:
            raise WriteBlocked(
                f"Billing rule: {live.get('name')} has revenue and outstanding AR, so its parent must not "
                f"change. Create a new account and set chow_current_account instead.")


def check_survivor(client, change):
    target_id = change["fields"]["duplicate_of_account"]
    if target_id == change["account_id"]:
        raise WriteBlocked("An account cannot be a duplicate of itself.")
    target = client.get(f"/accounts/{target_id}")
    if target.get("duplicate_of_account"):
        raise WriteBlocked(f"The surviving account {target.get('name')} is itself marked as a duplicate.")
    if target.get("status") == "Inactive":
        raise WriteBlocked(f"The surviving account {target.get('name')} is Inactive. Approve its fix first.")


def find_existing(client, fields):
    """An account with the same name in the same city under the same parent, if one exists."""
    for account in client.list_all("/accounts", params={"q": fields["name"]}):
        if (text(account.get("name")).strip().lower() == text(fields["name"]).strip().lower()
                and text(account.get("billing_city")).strip().lower() == text(fields.get("billing_city")).strip().lower()
                and text(account.get("parent_id")) == text(fields.get("parent_id"))):
            return account
    return None


# --------------------------------------------------------------------------- plan (read-only)
def plan(client, proposal, record=None):
    """Read the live CRM and describe exactly what approving would do. Sends no writes.

    Returns {"steps": [...], "blocked": None or the reason}. Used for the confirm page and
    again inside apply_proposal, so the checks run right before any write.
    """
    refs = dict((record or {}).get("refs", {}))
    steps = []
    try:
        for change in proposal["changes"]:
            if change["op"] == "create_account":
                if change["ref"] in refs:
                    steps.append({"kind": "skip", "method": "", "path": "", "account": "(already created)",
                                  "rows": [], "body": None,
                                  "note": f"Already created on an earlier attempt: {refs[change['ref']]}"})
                    continue
                check_fields(change["fields"], CREATE_FIELDS)
                existing = find_existing(client, change["fields"])
                if existing:
                    raise WriteBlocked(
                        f"An account named '{change['fields']['name']}' already exists in "
                        f"{change['fields'].get('billing_city')} under Bellhaven ({existing.get('account_id')}). "
                        f"Not creating a second one.")
                steps.append({"kind": "create", "method": "POST", "path": "/accounts",
                              "account": f"New account: {change['fields']['name']}",
                              "rows": [{"field": k, "live": "", "new": v} for k, v in change["fields"].items()],
                              "body": change["fields"], "note": ""})
            elif change["op"] == "update_account":
                live = client.get(f"/accounts/{change['account_id']}")
                check_update(change, live)
                if "duplicate_of_account" in change["fields"]:
                    check_survivor(client, change)
                steps.append({"kind": "update", "method": "PATCH", "path": f"/accounts/{change['account_id']}",
                              "account": live.get("name"),
                              "rows": [{"field": k, "live": live.get(k), "new": show(v)}
                                       for k, v in change["fields"].items()],
                              "body": change["fields"], "note": ""})
            else:
                raise WriteBlocked(f"Unknown operation '{change['op']}'")
    except WriteBlocked as error:
        return {"steps": steps, "blocked": str(error)}
    return {"steps": steps, "blocked": None}


# --------------------------------------------------------------------------- apply
def verify(client, expected):
    """Re-read each changed account and report any field that is not what we wrote."""
    problems = []
    for account_id, fields in expected:
        live = client.get(f"/accounts/{account_id}")
        for key, wanted in fields.items():
            if text(live.get(key)) != text(wanted):
                problems.append({"account_id": account_id, "field": key, "expected": wanted,
                                 "found": live.get(key)})
    return problems


def apply_proposal(client, proposal, record=None, dry_run=True, progress=None):
    """Approve one proposal. Returns a result dict; raises WriteBlocked or WriteFailed.

    progress(refs) is called right after an account is created so its id is saved before step 2.
    """
    checked = plan(client, proposal, record)
    if checked["blocked"]:
        raise WriteBlocked(checked["blocked"])
    if dry_run:
        return {"dry_run": True, "plan": checked["steps"], "requests": [], "verified": None, "problems": []}

    refs = dict((record or {}).get("refs", {}))
    sent, expected = [], []
    try:
        for change in proposal["changes"]:
            if change["op"] == "create_account":
                if change["ref"] in refs:
                    continue  # created on an earlier attempt: resume at the next step
                response = client.request("POST", "/accounts", json_body=change["fields"])
                new_id = extract_id(response)
                if not new_id:
                    raise WriteFailed("The account may have been created, but its id was not in the reply. "
                                      "Refresh the CRM data and check before retrying.", refs)
                refs[change["ref"]] = new_id
                if progress:
                    progress(refs)
                sent.append({"method": "POST", "path": "/accounts", "body": change["fields"], "result": new_id})
                expected.append((new_id, {k: change["fields"][k] for k in ("name", "parent_id", "status")
                                          if k in change["fields"]}))
            else:
                body = resolve(change["fields"], refs)
                client.request("PATCH", f"/accounts/{change['account_id']}", json_body=body)
                sent.append({"method": "PATCH", "path": f"/accounts/{change['account_id']}", "body": body,
                             "result": "ok"})
                expected.append((change["account_id"], body))
    except WriteFailed:
        raise
    except Exception as error:  # ApiError and anything else raised while sending
        raise WriteFailed(str(error), refs) from error

    problems = verify(client, expected)
    return {"dry_run": False, "plan": checked["steps"], "requests": sent, "refs": refs,
            "verified": not problems, "problems": problems}
