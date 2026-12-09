#!/usr/bin/env python3
"""Step 3 of the Bellhaven pipeline: match website locations to CRM accounts and classify them.

Reads   data/website_locations.csv, data/crm_accounts.csv, data/crm_contacts.csv
Writes  data/proposals.json (full detail, with the exact API changes) and data/proposals.csv (summary)

This step NEVER writes to the CRM. It only proposes. Each proposal carries its evidence, the
planned API changes, and a ready-to-use note explaining the change. Nothing is applied until a
person approves it in the review app.

Every website location lands in exactly one of five buckets:
  Confident match            - right account, nothing to change
  Match, Needs Update        - right account, but wrong parent / outdated name / etc.
  No CRM account yet         - on the website, nothing in the CRM -> create one
  In CRM, gone from website  - under the Bellhaven parent, but not on the website
  Duplicate                  - a second CRM account for the same location -> mark the loser

How an account is matched to a location (strongest evidence first):
  1. address  - same street (after normalizing "Blvd" = "Boulevard", "W" = "West") plus same ZIP or city
  2. name     - same or very similar name (after normalizing) plus same city and state
  3. area     - same city and ZIP only. Too weak to match; used only to warn a human.

Usage:  python3 match_locations.py
"""
import csv
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

from decisions import DecisionStore, annotate, needs_review

DATA_DIR = Path(__file__).resolve().parent / "data"
BELLHAVEN_PARENT_NAME = "Bellhaven Senior Living (Parent Account)"

CONFIDENT = "Confident match"
FIX = "Match, Needs Update"
NEW = "No CRM account yet"
GONE = "In CRM, gone from website"
DUP = "Duplicate"
BUCKETS = [CONFIDENT, FIX, NEW, GONE, DUP]

# Website wording -> CRM care_type wording (confirmed equal on every exact match in the real data)
CARE_MAP = {
    "Assisted Living": "Assisted Living",
    "Memory Support": "Memory Care",
    "Short-Term Rehabilitation & Nursing": "Skilled Nursing",
    "Independent Living": "Independent Living",
}
NAME_STOPWORDS = {"the", "of", "at", "and", "in", "a"}
NAME_SYNONYMS = {"rehab": "rehabilitation", "centre": "center", "ctr": "center"}
STREET_WORDS = {
    "st": "street", "str": "street", "rd": "road", "ave": "avenue", "av": "avenue",
    "blvd": "boulevard", "ln": "lane", "dr": "drive", "ct": "court", "cir": "circle",
    "pl": "place", "pkwy": "parkway", "hwy": "highway", "ter": "terrace", "trl": "trail",
    "sq": "square", "n": "north", "s": "south", "e": "east", "w": "west",
    "ne": "northeast", "nw": "northwest", "se": "southeast", "sw": "southwest",
}


# --------------------------------------------------------------------------- normalizing
def norm_street(street):
    """'199 Barks Rd W' -> '199 barks road west'. Returns None for PO boxes or blanks."""
    text = (street or "").lower().strip()
    if re.match(r"^(p\.?\s*o\.?\s*box|post office box)\b", text):
        return None
    text = re.sub(r"[^a-z0-9 ]", " ", text)
    text = re.sub(r"\b(suite|ste|unit|apt|building|bldg)\b.*$", "", text)
    tokens = [STREET_WORDS.get(token, token) for token in text.split()]
    return " ".join(tokens) or None


def name_tokens(name):
    text = (name or "").lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9 ]", " ", text).replace("healthcare", "health care")
    return frozenset(NAME_SYNONYMS.get(t, t) for t in text.split() if t not in NAME_STOPWORDS)


def name_relation(name_a, name_b):
    """'same' (identical after normalizing), 'similar' (75%+ words shared) or 'different'."""
    a, b = name_tokens(name_a), name_tokens(name_b)
    if a == b:
        return "same"
    if not a or not b:
        return "different"
    return "similar" if len(a & b) / len(a | b) >= 0.75 else "different"


def norm_place(city, state):
    return ((city or "").strip().lower(), (state or "").strip().upper())


def zip5(value):
    return (value or "").strip()[:5]


def money(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def dollars(value):
    return f"${money(value):,.0f}"


def sentence(text):
    """Capitalize only the first letter (str.capitalize() would lowercase the company names)."""
    return text[:1].upper() + text[1:]


def slug_of(url):
    return url.rstrip("/").rsplit("/", 1)[-1]


# --------------------------------------------------------------------------- context
class Context:
    def __init__(self, accounts, contacts):
        self.accounts = accounts
        self.by_id = {a["account_id"]: a for a in accounts}
        parents = [a for a in accounts if a["name"] == BELLHAVEN_PARENT_NAME]
        if not parents:
            raise SystemExit(f"Could not find the parent account named '{BELLHAVEN_PARENT_NAME}'")
        self.bh_id = parents[0]["account_id"]
        self.bh_name = parents[0]["name"].replace(" (Parent Account)", "")
        parent_ids = {a["parent_id"] for a in accounts if a["parent_id"]}
        parent_ids |= {a["account_id"] for a in accounts if a["name"].endswith("(Parent Account)")}
        # Facilities only. Accounts an earlier run already resolved are left out so a re-run never
        # proposes them again: a duplicate that points at its survivor, and an old account whose
        # billing history was handed to a new account (chow_current_account).
        self.pool = [a for a in accounts if a["account_id"] not in parent_ids
                     and not a.get("duplicate_of_account") and not a.get("chow_current_account")]
        self.contact_count = defaultdict(int)
        for contact in contacts:
            self.contact_count[contact["account_id"]] += 1

    def parent_label(self, account):
        if not account["parent_id"]:
            return "no parent"
        label = account.get("parent_name") or self.by_id.get(account["parent_id"], {}).get("name", "")
        return label.replace(" (Parent Account)", "") or account["parent_id"]

    def has_billing(self, account):
        return money(account["lifetime_revenue"]) > 0 or money(account["outstanding_ar"]) > 0

    def billing_text(self, account):
        return (f"lifetime revenue {dollars(account['lifetime_revenue'])}, "
                f"outstanding AR {dollars(account['outstanding_ar'])}")


# --------------------------------------------------------------------------- matching
def relate(location, account):
    """Return (tier, facts) describing how strongly this account matches the location."""
    loc_street, acct_street = norm_street(location["street"]), norm_street(account["billing_street"])
    street_eq = bool(loc_street and acct_street and loc_street == acct_street)
    city_eq = norm_place(location["city"], location["state"]) == norm_place(
        account["billing_city"], account["billing_state"])
    zip_eq = bool(zip5(location["zip"]) and zip5(location["zip"]) == zip5(account["billing_zip"]))
    relation = name_relation(location["name"], account["name"])
    facts = {"street_eq": street_eq, "city_eq": city_eq, "zip_eq": zip_eq, "name": relation}
    if street_eq and (zip_eq or city_eq):
        return "address", facts
    if city_eq and relation in ("same", "similar"):
        return "name", facts
    if city_eq and zip_eq:
        return "area", facts
    return None, facts


def survivor_sort_key(account, facts, ctx, location=None):
    """Best account sorts first. The record already under Bellhaven Senior Living wins (Bellhaven most likely
    acquired the community, so the other copies are leftovers), then a record with no parent over one still under
    another company, then billing history, then Active, then name,
    then contacts, then the street written exactly as the website writes it."""
    rank = {"same": 0, "similar": 1, "different": 2}[facts["name"]]
    exact_street = bool(location) and account["billing_street"].strip().lower() == location["street"].strip().lower()
    # Bellhaven first; then no parent; a record still under another company is the leftover from before the sale.
    parent_rank = 0 if account["parent_id"] == ctx.bh_id else (1 if not account["parent_id"] else 2)
    return (parent_rank, not ctx.has_billing(account),
            account["status"] != "Active", rank, -ctx.contact_count[account["account_id"]], not exact_street)


def match_evidence(location, account, facts):
    lines = []
    if facts["street_eq"]:
        lines.append(f"Same street address: website '{location['street']}', CRM '{account['billing_street']}'")
    if facts["name"] == "same":
        lines.append(f"Name matches after normalizing: website '{location['name']}', CRM '{account['name']}'")
    elif facts["name"] == "similar":
        lines.append(f"Name is very similar: website '{location['name']}', CRM '{account['name']}'")
    elif facts["street_eq"]:
        lines.append(f"Name differs: website '{location['name']}', CRM '{account['name']}'")
    if facts["city_eq"]:
        lines.append(f"Same city and state: {location['city']}, {location['state']}")
    if facts["zip_eq"]:
        lines.append(f"Same ZIP: {location['zip']}")
    elif facts["street_eq"] and facts["city_eq"]:
        lines.append(f"ZIP differs: website {location['zip']}, CRM {account['billing_zip']}")
    return lines


def confidence_of(facts):
    strong = (facts["street_eq"] and facts["zip_eq"]) or (facts["name"] == "same" and facts["city_eq"])
    return "high" if strong else "medium"


# --------------------------------------------------------------------------- proposals
def proposal(proposal_id, bucket, location, account, **fields):
    base = {
        "proposal_id": proposal_id, "bucket": bucket,
        "slug": slug_of(location["source_url"]) if location else None, "candidates": [],
        "location": location["name"] if location else None,
        "location_url": location["source_url"] if location else None,
        "account_id": account["account_id"] if account else None,
        "account_name": account["name"] if account else None,
        "action_required": False, "confidence": "high", "needs_decision": False,
        "summary": "", "evidence": [], "changes": [], "note": "",
    }
    base.update(fields)
    return base


def update_change(account, fields):
    """An update_account change. 'before' records what we saw, so the writer can detect drift."""
    return {"op": "update_account", "account_id": account["account_id"], "fields": fields,
            "before": {key: account.get(key, "") for key in fields}}


def candidate_rows(strong, ctx):
    """Every account that looks like the same location, current survivor first (for the review app)."""
    return [{"account_id": a["account_id"], "name": a["name"], "parent": ctx.parent_label(a),
             "status": a["status"], "street": a["billing_street"], "billing": ctx.billing_text(a),
             "contacts": ctx.contact_count[a["account_id"]]} for a, _ in strong]


def location_proposal(location, account, facts, ctx, weak=()):
    """One matched account: either a confident match, or a fix (wrong parent, outdated name, ...)."""
    slug = slug_of(location["source_url"])
    evidence = match_evidence(location, account, facts)
    for other in weak:
        evidence.append(f"Left alone: '{other['name']}' ({ctx.parent_label(other)}) shares the city and ZIP but "
                        f"has a different name and street, so it is treated as a different facility")
    reasons, fields = [], {}
    rev, ar = money(account["lifetime_revenue"]), money(account["outstanding_ar"])
    chow = False

    if account["parent_id"] != ctx.bh_id:
        was = ctx.parent_label(account)
        evidence.append(f"Parent is '{was}'; this location is on the Bellhaven website")
        evidence.append(f"Billing check: {ctx.billing_text(account)}")
        if rev > 0 and ar > 0:
            chow = True
        else:
            fields["parent_id"] = ctx.bh_id
            reasons.append(f"moved from {was} to {ctx.bh_name}")
    if not chow:
        if facts["name"] == "different":
            fields["name"] = location["name"]
            reasons.append(f"renamed from '{account['name']}' to match the website")
        if account["status"] == "Inactive":
            fields["status"] = "Active"
            reasons.append("reactivated because the website lists it")
        if facts["street_eq"] and facts["city_eq"] and not facts["zip_eq"]:
            fields["billing_zip"] = zip5(location["zip"])
            reasons.append(f"ZIP corrected from {account['billing_zip']} to {zip5(location['zip'])}")
    care_offered = {CARE_MAP.get(c.strip(), c.strip()) for c in location["care_offerings"].split(";") if c.strip()}
    if account["care_type"] and care_offered and account["care_type"] not in care_offered:
        evidence.append(f"Care type differs: website {location['care_offerings']}, CRM {account['care_type']} (not changed)")

    if not fields and not chow:
        return proposal(f"ok:{slug}:{account['account_id']}", CONFIDENT, location, account,
                        confidence=confidence_of(facts), summary="Matches the website. No change needed.",
                        evidence=evidence)

    if chow:
        new_fields = new_account_fields(location, ctx)
        new_fields["note"] = (f"Created from the Bellhaven website. The existing account '{account['name']}' "
                              f"({account['account_id']}) has revenue history and open AR, so it was left under "
                              f"{ctx.parent_label(account)} per the billing procedure and its "
                              f"chow_current_account now points here.")
        changes = [
            {"op": "create_account", "ref": "new_account", "fields": new_fields},
            update_change(account, {"chow_current_account": "@new_account"}),
        ]
        return proposal(f"fix:{slug}:{account['account_id']}", FIX, location, account,
                        action_required=True, confidence=confidence_of(facts),
                        summary=(f"Billing rule: do not re-parent. Create a new account under {ctx.bh_name} and "
                                 f"point the old account's chow_current_account at it"),
                        evidence=evidence, changes=changes,
                        note=new_fields["note"])
    note = "Updated from the Bellhaven website: " + "; ".join(reasons) + "."
    fields["note"] = note
    return proposal(f"fix:{slug}:{account['account_id']}", FIX, location, account,
                    action_required=True, confidence=confidence_of(facts),
                    summary=sentence("; ".join(reasons)), evidence=evidence, note=note,
                    changes=[update_change(account, fields)])


def duplicate_proposal(location, loser, facts, survivor, needs_decision, ctx, chosen=False):
    slug = slug_of(location["source_url"])
    under_bh = survivor["parent_id"] == ctx.bh_id
    note = (f"Duplicate of {survivor['name']} ({survivor['account_id']}); both describe "
            f"'{location['name']}' on the Bellhaven website"
            + (", and the kept record is under Bellhaven Senior Living, which likely acquired this community" if under_bh
               else ", and the kept record is the one being moved under Bellhaven Senior Living")
            + ". Marked Inactive because the CRM has no merge.")
    evidence = match_evidence(location, loser, facts)
    evidence.append(f"Keeping '{survivor['name']}' (parent {ctx.parent_label(survivor)}, {survivor['status']}, "
                    f"{ctx.billing_text(survivor)}, {ctx.contact_count[survivor['account_id']]} contacts)")
    evidence.append(f"Losing copy '{loser['name']}' (parent {ctx.parent_label(loser)}, {loser['status']}, "
                    f"{ctx.billing_text(loser)}, {ctx.contact_count[loser['account_id']]} contacts)")
    if chosen:
        evidence.append("Survivor chosen by the reviewer")
    if ctx.has_billing(loser):
        evidence.append("The losing copy has billing history: confirm before marking it Inactive")
        needs_decision = needs_decision or not chosen
    if needs_decision:
        evidence.append("Signals do not clearly pick a survivor: a person should choose")
    return proposal(f"dup:{slug}:{loser['account_id']}", DUP, location, loser,
                    action_required=True, needs_decision=needs_decision,
                    confidence="medium" if needs_decision else confidence_of(facts),
                    summary=(f"Mark '{loser['name']}' ({loser['account_id']}) as a duplicate of "
                             f"'{survivor['name']}' ({survivor['account_id']}) and set it Inactive"),
                    evidence=evidence, note=note,
                    changes=[update_change(loser, {"duplicate_of_account": survivor["account_id"],
                                                   "status": "Inactive", "note": note})])


def new_account_fields(location, ctx):
    offerings = [c.strip() for c in location["care_offerings"].split(";") if c.strip()]
    return {
        "name": location["name"], "parent_id": ctx.bh_id,
        "billing_street": location["street"], "billing_city": location["city"],
        "billing_state": location["state"], "billing_zip": location["zip"],
        "care_type": CARE_MAP.get(offerings[0], offerings[0]) if offerings else "",
        "phone": location["phone"], "status": "Active",
    }


def new_proposal(location, weak_accounts, ctx):
    slug = slug_of(location["source_url"])
    fields = new_account_fields(location, ctx)
    evidence = [f"No CRM account shares this street address or a similar name in {location['city']}, {location['state']}",
                f"Website care offerings: {location['care_offerings']}"]
    note = "Created from the Bellhaven website; no matching CRM account was found."
    fields["note"] = note
    decision = bool(weak_accounts)
    for account in weak_accounts:
        evidence.append(f"Possible existing account, verify first: '{account['name']}' "
                        f"({ctx.parent_label(account)}) has the same city and ZIP but a different name and street")
    return proposal(f"new:{slug}", NEW, location, None, action_required=True,
                    confidence="low" if decision else "high", needs_decision=decision,
                    summary=("Create a new account under " + ctx.bh_name +
                             (" (check the possible existing account first)" if decision else "")),
                    evidence=evidence, note=note,
                    changes=[{"op": "create_account", "ref": "new_account", "fields": fields}])


def new_owner_at_same_address(account, ctx):
    """Another company's active account at the exact same street and ZIP: the community was most likely sold."""
    street, zip_code = norm_street(account["billing_street"]), zip5(account["billing_zip"])
    if not street or not zip_code:
        return None
    others = [a for a in ctx.pool if a["account_id"] != account["account_id"] and a["parent_id"]
              and a["parent_id"] != ctx.bh_id and a["status"] == "Active"
              and norm_street(a["billing_street"]) == street and zip5(a["billing_zip"]) == zip_code]
    return others[0] if len(others) == 1 else None  # two or more candidates: leave it to a person


def sold_proposal(account, successor, ctx):
    """Gone from the Bellhaven website, and another company's account sits at the same address (a CHOW out)."""
    owner = ctx.parent_label(successor)
    evidence = ["Child of the Bellhaven parent account, but not on the Bellhaven website",
                f"{successor['name']} ({owner}) is at the same address: {successor['billing_street']}, "
                f"{successor['billing_city']} {successor['billing_state']} {successor['billing_zip']}",
                f"Billing check: {ctx.billing_text(account)}"]
    rev, ar = money(account["lifetime_revenue"]), money(account["outstanding_ar"])
    if rev > 0 and ar > 0:
        note = (f"Not on the Bellhaven website; {successor['name']} ({owner}) now operates this address. "
                "Left under Bellhaven because it has revenue and outstanding AR (Billing SOP); "
                "chow_current_account points to the new owner's account.")
        evidence.append("Revenue and outstanding AR: keep this account as is and link it to the new owner (Billing SOP)")
        fields = {"chow_current_account": successor["account_id"], "note": note}
        summary = f"Sold to {owner}: link CHOW Current Account to {successor['name']}"
    else:
        note = (f"Not on the Bellhaven website; {successor['name']} ({owner}) now operates this address. "
                "No revenue and AR together, so this record is marked a duplicate of the new owner's account.")
        evidence.append("No revenue and AR together: mark as a duplicate of the new owner's account")
        fields = {"duplicate_of_account": successor["account_id"], "status": "Inactive", "note": note}
        summary = f"Sold to {owner}: mark as duplicate of {successor['name']}"
    return proposal(f"gone:{account['account_id']}", GONE, None, account, action_required=True,
                    summary=summary, evidence=evidence, note=note, changes=[update_change(account, fields)])


def gone_proposal(account, ctx):
    successor = new_owner_at_same_address(account, ctx)
    if successor:
        return sold_proposal(account, successor, ctx)
    evidence = ["Child of the Bellhaven parent account, but not matched to any location on the website",
                f"Status {account['status']}, {ctx.billing_text(account)}, "
                f"{ctx.contact_count[account['account_id']]} contacts"]
    if account["status"] in ("Inactive", "Needs Review"):
        return proposal(f"gone:{account['account_id']}", GONE, None, account,
                        summary=f"Already {account['status']}. No change needed.", evidence=evidence)
    note = "Not listed on the Bellhaven website at the latest check. Flagged for review, not deactivated."
    if ctx.has_billing(account):
        note += " Has revenue and/or open AR, so confirm before deactivating."
        evidence.append("Has billing history: confirm before deactivating")
    return proposal(f"gone:{account['account_id']}", GONE, None, account, action_required=True,
                    needs_decision=ctx.has_billing(account), summary="Set status to Needs Review with a note",
                    evidence=evidence, note=note,
                    changes=[update_change(account, {"status": "Needs Review", "note": note})])


# --------------------------------------------------------------------------- main logic
def build_proposals(website, accounts, contacts, overrides=None):
    ctx = Context(accounts, contacts)
    proposals, claimed, claims = [], set(), defaultdict(list)

    for location in sorted(website, key=lambda row: slug_of(row["source_url"])):
        strong, weak = [], []
        for account in ctx.pool:
            tier, facts = relate(location, account)
            if tier in ("address", "name"):
                strong.append((account, facts))
            elif tier == "area":
                weak.append(account)
        if not strong:
            proposals.append(new_proposal(location, weak, ctx))
            continue
        strong.sort(key=lambda pair: survivor_sort_key(pair[0], pair[1], ctx, location) + (pair[0]["account_id"],))
        keys = [survivor_sort_key(a, f, ctx, location) for a, f in strong]
        tie = len(strong) > 1 and (keys[0] == keys[1] or (ctx.has_billing(strong[0][0]) and ctx.has_billing(strong[1][0])))
        forced, chosen = (overrides or {}).get(slug_of(location["source_url"])), False
        if forced and any(a["account_id"] == forced for a, _ in strong):
            strong.sort(key=lambda pair: pair[0]["account_id"] != forced)  # stable: reviewer's pick first
            tie, chosen = False, True
        (survivor, survivor_facts), losers = strong[0], strong[1:]
        candidates = candidate_rows(strong, ctx) if len(strong) > 1 else []
        for account, _ in strong:
            claimed.add(account["account_id"])
            claims[account["account_id"]].append(location["name"])
        main_proposal = location_proposal(location, survivor, survivor_facts, ctx, weak)
        main_proposal["candidates"] = candidates
        proposals.append(main_proposal)
        for loser, facts in losers:
            dup = duplicate_proposal(location, loser, facts, survivor, tie, ctx, chosen)
            dup["candidates"] = candidates
            proposals.append(dup)

    for account in ctx.pool:
        if account["parent_id"] == ctx.bh_id and account["account_id"] not in claimed:
            proposals.append(gone_proposal(account, ctx))

    order = {bucket: index for index, bucket in enumerate(BUCKETS)}
    proposals.sort(key=lambda p: (order[p["bucket"]], (p["location"] or p["account_name"] or "").lower(),
                                  p["proposal_id"]))
    diagnostics = {
        "website_locations": len(website),
        "bellhaven_children": sum(1 for a in ctx.pool if a["parent_id"] == ctx.bh_id),
        "claimed_by_several_locations": {k: v for k, v in claims.items() if len(v) > 1},
        "bellhaven_named_outside_parent_and_unclaimed": [
            f"{a['name']} ({ctx.parent_label(a)})" for a in ctx.pool
            if "bellhaven" in a["name"].lower() and a["parent_id"] != ctx.bh_id and a["account_id"] not in claimed],
    }
    return proposals, diagnostics


# --------------------------------------------------------------------------- files
def read_rows(name, directory=None):
    with open(Path(directory or DATA_DIR) / name, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def write_outputs(proposals, diagnostics, directory=None):
    out_dir = Path(directory or DATA_DIR)
    counts = {bucket: sum(1 for p in proposals if p["bucket"] == bucket) for bucket in BUCKETS}
    payload = {"counts": counts, "diagnostics": diagnostics, "proposals": proposals}
    with open(out_dir / "proposals.json", "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False)
    columns = ["proposal_id", "bucket", "location", "account_name", "account_id", "action_required",
               "decision_state", "confidence", "needs_decision", "summary"]
    with open(out_dir / "proposals.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(proposals)
    return counts


def main():
    website = read_rows("website_locations.csv")
    accounts = read_rows("crm_accounts.csv")
    contacts = read_rows("crm_contacts.csv")
    store = DecisionStore(DATA_DIR)
    proposals, diagnostics = build_proposals(website, accounts, contacts, store.overrides())
    annotate(proposals, store)
    counts = write_outputs(proposals, diagnostics)

    print(f"Website locations: {diagnostics['website_locations']}   "
          f"Bellhaven children in CRM: {diagnostics['bellhaven_children']}\n")
    for bucket in BUCKETS:
        print(f"{bucket:28s} {counts[bucket]:3d}")
    waiting = sum(1 for p in proposals if needs_review(p))
    acted = sum(1 for p in proposals if p["action_required"] and p["decision_state"] in ("applied", "rejected"))
    print(f"\nStill to review: {waiting}   Already decided (hidden from the review queue): {acted}\n")
    for bucket in BUCKETS[1:]:
        rows = [p for p in proposals if p["bucket"] == bucket and p["decision_state"] != "applied"]
        if rows:
            print(f"--- {bucket} ---")
            for p in rows:
                flag = "  [DECIDE]" if p["needs_decision"] else ""
                print(f"  {(p['location'] or p['account_name'])[:44]:44s} {p['summary'][:90]}{flag}")
    for label, value in diagnostics.items():
        if label.startswith(("claimed", "bellhaven_named")) and value:
            print(f"\nCheck ({label}): {value}")
    print(f"\nWrote {DATA_DIR / 'proposals.json'} and proposals.csv. Nothing was written to the CRM.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
