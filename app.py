#!/usr/bin/env python3
"""Review app: see each proposed CRM change with its evidence, then approve or reject it.

Run:
  python3 app.py              live (default): Approve writes the change to your CRM copy through the API
  python3 app.py --dry-run    practice mode: Approve shows what WOULD be sent and sends nothing

Then open http://127.0.0.1:5051

Rules this app follows:
  - Opening pages, rejecting, choosing a survivor and refreshing never write to the CRM.
  - A write happens only when you press Approve on the confirm page, and only through writer.py,
    which re-checks the live CRM first.
  - Every decision is saved in data/decisions.json and every event in data/audit_log.jsonl,
    so the daily pipeline does not propose decided items again.
"""
import argparse
import secrets
import sys
from pathlib import Path

from flask import Flask, abort, flash, redirect, render_template, request, url_for

import decisions
import match_locations as ml
import pull_crm
import writer
from api_client import CRMClient

DATA_DIR = Path(__file__).resolve().parent / "data"
FIELD_LABELS = {"parent_id": "Parent account", "name": "Account name", "status": "Status", "billing_zip": "Billing ZIP",
                "note": "Note", "duplicate_of_account": "Duplicate of", "chow_current_account": "CHOW current account",
                "billing_street": "Billing street", "billing_city": "Billing city", "billing_state": "Billing state",
                "care_type": "Care type", "phone": "Phone"}

# Field grid in the same order and wording as the Meridian CRM account page (3 columns x 4 rows).
CARD_FIELDS = [("parent_id", "Parent Account"), ("status", "Status"), ("care_type", "Care Type"),
               ("phone", "Phone"), ("billing_street", "Billing Street"), ("city_state_zip", "Billing City / State / ZIP"),
               ("lifetime_revenue", "Lifetime Revenue"), ("outstanding_ar", "Outstanding AR"),
               ("chow_current_account", "CHOW Current Account"), ("duplicate_of_account", "Duplicate Of"),
               ("note", "Note"), ("updated_at", "Last Updated")]


def show_value(key, record, names):
    """One CRM field as the Meridian page shows it."""
    if key == "city_state_zip":
        city, state, zip_code = (str(record.get(k) or "").strip() for k in ("billing_city", "billing_state", "billing_zip"))
        text = f"{city}, {state} {zip_code}".strip(" ,") if (city or state or zip_code) else ""
        return text or "\u2014"
    value = record.get(key)
    if value in (None, ""):
        return "\u2014"
    value = str(value)
    if key in ("lifetime_revenue", "outstanding_ar"):
        try:
            return f"${float(value):,.0f}"
        except ValueError:
            return value
    if key in ("parent_id", "chow_current_account", "duplicate_of_account"):
        if value.startswith("@"):
            return "The new account (id set when approved)"
        return names.get(value, value)
    return value


def card(record, names, before=None):
    """Cells for one account card. With before, cells that differ are marked changed (old value kept)."""
    cells = []
    for key, label in CARD_FIELDS:
        new = show_value(key, record, names)
        old = show_value(key, before, names) if before is not None else None
        cells.append({"key": key, "label": label, "value": new, "old": old,
                      "changed": before is not None and new != old})
    return cells


def proposed_cards(proposal, by_id, names):
    """One Meridian-style card per step of the proposed change."""
    cards = []
    for step, change in enumerate(proposal["changes"], 1):
        if change["op"] == "create_account":
            fields = change["fields"]
            cards.append({"step": step, "action": "Create new account", "name": fields.get("name"), "old_name": None,
                          "account_id": "New id assigned by the CRM",
                          "cells": card(fields, names, before={})})
        else:
            current = dict(by_id.get(change["account_id"]) or change.get("before") or {})
            after = {**current, **change["fields"]}
            renamed = "name" in change["fields"] and change["fields"]["name"] != current.get("name")
            cards.append({"step": step, "action": "Update account", "name": after.get("name"),
                          "old_name": current.get("name") if renamed else None, "account_id": change["account_id"],
                          "cells": card(after, names, before=current)})
    return cards


def evidence_rows(lines):
    """Split 'Check: detail' evidence lines into two short columns."""
    rows = []
    for line in lines:
        head, sep, tail = line.partition(": ")
        if sep and len(head) <= 60:
            rows.append((head, tail))
        elif line.startswith("Parent is"):
            rows.append(("Current parent", line[len("Parent is "):]))
        else:
            rows.append(("Note", line))
    return rows


ACTION_LABELS = {"parent_id": "Parent Account", "name": "Account Name", "status": "Status", "billing_zip": "Billing ZIP",
                 "billing_street": "Billing Street", "duplicate_of_account": "Duplicate Of",
                 "chow_current_account": "CHOW Current Account", "care_type": "Care Type", "phone": "Phone"}


def change_lines(proposal, names=None):
    """The proposed change in plain words, e.g. 'Update Account Name to X and Parent Account to Y'."""
    names = names or {}

    def value(key, raw):
        raw = str(raw)
        if raw.startswith("@"):
            return "the new account"
        if key in ("parent_id", "duplicate_of_account", "chow_current_account"):
            raw = names.get(raw, raw)
        return raw.replace(" (Parent Account)", "")

    parts = []
    for change in proposal.get("changes", []):
        fields = change["fields"]
        if change["op"] == "create_account":
            text = f"Create Account {fields.get('name', '')}".strip()
            if fields.get("parent_id"):
                text += f" under {value('parent_id', fields['parent_id'])}"
            parts.append(text)
        else:
            parts.extend(f"Update {ACTION_LABELS.get(k, k)} to {value(k, v)}" for k, v in fields.items() if k != "note")
    return parts or ["No change"]


def money_text(value):
    try:
        return f"${float(value or 0):,.0f}"
    except ValueError:
        return str(value)


def match_basis(proposal):
    """Which facts tie the CRM account to the website community, from the matcher's checks."""
    facts = []
    for line in proposal.get("evidence", []):
        if line.startswith("Same street address"):
            facts.append("same street address")
        elif line.startswith("Name matches"):
            facts.append("same name")
        elif line.startswith("Same ZIP"):
            facts.append("same ZIP")
        elif line.startswith("Same city and state"):
            facts.append("same city and state")
    return facts


def why_rows(proposal, account, website, by_id, names, site_count):
    """For each proposed field: why it should change and where the correct value comes from."""
    web_src = ({"text": "Bellhaven website", "url": website["source_url"]} if website
               else {"text": "Bellhaven website", "url": None})
    web_where = (f"{website['street']}, {website['city']}, {website['state']} {website['zip']}" if website else "")
    rows = []
    basis = match_basis(proposal)
    if account and website and basis:
        rows.append({"change": "Match", "why": f"This CRM account is the website's {website['name']}: "
                     + ", ".join(basis) + ".", "source": {"text": "Website vs. CRM", "url": None}})

    for change in proposal.get("changes", []):
        fields = change["fields"]
        if change["op"] == "create_account":
            if any(c["op"] == "update_account" and "chow_current_account" in c["fields"] for c in proposal["changes"]):
                rows.append({"change": "Create Account",
                             "why": f"This account has lifetime revenue {money_text(account.get('lifetime_revenue'))} and "
                                    f"outstanding AR {money_text(account.get('outstanding_ar'))}, so its parent can't be changed. "
                                    "A new account is created under Bellhaven Senior Living instead.",
                             "source": {"text": "CRM billing fields + Billing SOP", "url": None}})
            else:
                why = f"The website lists {fields.get('name')} at {web_where}; no CRM account has this address or a similar name."
                if any(l.startswith("Possible existing account") for l in proposal["evidence"]):
                    why += " A possible existing account is flagged: check it before approving."
                rows.append({"change": "Create Account", "why": why, "source": web_src})
            continue
        target = by_id.get(change["account_id"]) or {}
        before = change.get("before", {})
        for key, new in fields.items():
            if key == "note":
                continue
            old = before.get(key, target.get(key))
            if key == "parent_id":
                now = (f"The CRM has it under {names.get(old, old).replace(' (Parent Account)', '')}." if old
                       else "The CRM lists it with no parent (normal for an independent facility, but this one is Bellhaven's).")
                rows.append({"change": "Parent Account",
                             "why": f"Listed on the Bellhaven website, so it belongs under Bellhaven Senior Living. {now}",
                             "source": web_src})
            elif key == "name":
                rows.append({"change": "Account Name",
                             "why": f"The website names this community '{new}'. The CRM has '{old}'.", "source": web_src})
            elif key == "billing_zip":
                rows.append({"change": "Billing ZIP",
                             "why": f"The website lists ZIP {new} for {website['street'] if website else 'this address'}. "
                                    f"The CRM has {old}.", "source": web_src})
            elif key == "duplicate_of_account":
                survivor = by_id.get(new) or {}
                why = (f"Same location as {survivor.get('name', new)} ({new}), which is kept. CRM rule: the extra copy "
                       "points to the kept account and is set Inactive (no merge or delete).")
                if proposal.get("needs_decision"):
                    why += " Which copy to keep is not clear: choose below."
                rows.append({"change": "Duplicate Of", "why": why,
                             "source": {"text": "CRM duplicate rule", "url": None}})
            elif key == "status" and new == "Inactive" and "duplicate_of_account" in fields:
                continue  # explained by the Duplicate Of row
            elif key == "status" and new == "Needs Review":
                why = (f"Under Bellhaven in the CRM, but not on the Bellhaven website (all {site_count} communities "
                       "checked). Flagged for review, not deactivated.")
                if float(target.get("lifetime_revenue") or 0) or float(target.get("outstanding_ar") or 0):
                    why += (f" It has lifetime revenue {money_text(target.get('lifetime_revenue'))} and outstanding AR "
                            f"{money_text(target.get('outstanding_ar'))}.")
                rows.append({"change": "Status", "why": why,
                             "source": {"text": "Bellhaven website directory", "url": None}})
            elif key == "status":
                rows.append({"change": "Status", "why": f"The website lists it as a current community. The CRM has {old}.",
                             "source": web_src})
            elif key in ("chow_current_account", "duplicate_of_account") and proposal["bucket"] == ml.GONE:
                owner = by_id.get(new) or {}
                why = (f"Not on the Bellhaven website, and {owner.get('name', new)} "
                       f"({(owner.get('parent_name') or 'another company').replace(' (Parent Account)', '')}) "
                       f"is at the same address ({target.get('billing_street', '')}): the community was most likely sold.")
                if key == "chow_current_account":
                    why += (f" This account has revenue {money_text(target.get('lifetime_revenue'))} and AR "
                            f"{money_text(target.get('outstanding_ar'))}, so it stays as is and points to the new owner's account.")
                else:
                    why += " No revenue and AR together, so this record is marked a duplicate of the new owner's account."
                rows.append({"change": ACTION_LABELS.get(key, key), "why": why,
                             "source": {"text": "CRM (same address) + Billing SOP", "url": None}})
            elif key == "status" and new == "Inactive" and proposal["bucket"] == ml.GONE:
                continue  # explained by the Duplicate Of row
            elif key == "chow_current_account":
                rows.append({"change": "CHOW Current Account",
                             "why": "Points the old account to the new one so billing history stays on the old account.",
                             "source": {"text": "Billing SOP", "url": None}})
            else:
                rows.append({"change": ACTION_LABELS.get(key, key), "why": f"Set to {new} (was {old}).",
                             "source": web_src})
    return rows


def change_title(proposal, names=None):
    """All proposed changes on one line, for messages."""
    return "; ".join(change_lines(proposal, names))


def why_short(proposal, account, website, by_id, names, site_count):
    """One short line per reason, for the queue table."""
    lines = []
    for row in why_rows(proposal, account, website, by_id, names, site_count):
        change = row["change"]
        if change == "Match":
            short = {"same street address": "address", "same name": "name", "same ZIP": "ZIP"}
            lines.append("Website match: same " + ", ".join(short[b] for b in match_basis(proposal) if b in short))
        elif change == "Parent Account":
            lines.append("Listed on the Bellhaven website")
        elif change == "Account Name":
            lines.append(f"Website name: {website['name']}" if website else "Website name differs")
        elif change == "Billing ZIP":
            lines.append(f"Website ZIP: {website['zip']}" if website else "Website ZIP differs")
        elif change == "Create Account" and account:
            lines.append(f"Revenue {money_text(account.get('lifetime_revenue'))} + AR "
                         f"{money_text(account.get('outstanding_ar'))}: Billing SOP")
        elif change == "Create Account":
            lines.append("On website; no CRM account found")
            if proposal.get("needs_decision"):
                lines.append("Possible existing account: check")
        elif change == "CHOW Current Account":
            continue  # covered by the Billing SOP line
        elif change == "Status" and proposal["bucket"] == ml.GONE:
            lines.append("Not on the Bellhaven website")
            if account and (float(account.get("lifetime_revenue") or 0) or float(account.get("outstanding_ar") or 0)):
                lines.append(f"Has billing: revenue {money_text(account.get('lifetime_revenue'))}, "
                             f"AR {money_text(account.get('outstanding_ar'))}")
        elif change == "Duplicate Of":
            kept = next((c["fields"]["duplicate_of_account"] for c in proposal["changes"]
                         if "duplicate_of_account" in c.get("fields", {})), "")
            kept_name = names.get(kept, kept)
            lines.append(f"Second record of {kept_name}, same location" if kept_name == proposal.get("account_name")
                         else f"Same location as {kept_name}")
            if proposal.get("needs_decision"):
                lines.append("Which copy to keep is unclear")
        else:
            lines.append(row["why"])
    return lines


def change_items(proposal, account, website, names, by_id=None):
    """One entry per individual change: the change in plain words plus the evidence for that change."""
    lines = change_lines(proposal, names)
    reasons = []
    for change in proposal.get("changes", []):
        fields = change["fields"]
        if change["op"] == "create_account":
            if account:  # CHOW: the matched account keeps its parent because of billing
                reasons.append([f"Revenue {money_text(account.get('lifetime_revenue'))} + AR "
                                f"{money_text(account.get('outstanding_ar'))}: parent can't change (Billing SOP)"])
            else:
                why = ["On the Bellhaven website; no CRM account found"]
                if proposal.get("needs_decision"):
                    why.append("Possible existing account: check")
                reasons.append(why)
            continue
        for key, new in fields.items():
            if key == "note":
                continue
            if key == "parent_id":
                reasons.append(["Listed on the Bellhaven website"])
            elif key == "name":
                reasons.append([f"Website name: {website['name']}" if website else "Website name differs"])
            elif key == "billing_zip":
                reasons.append([f"Website ZIP: {website['zip']}" if website else "Website ZIP differs"])
            elif key in ("chow_current_account", "duplicate_of_account") and proposal["bucket"] == ml.GONE:
                owner = names.get(new, new)
                why = ["Not on the Bellhaven website", f"{owner} is at the same address (likely sold)"]
                if key == "chow_current_account" and account:
                    why.append(f"Revenue {money_text(account.get('lifetime_revenue'))} + AR "
                               f"{money_text(account.get('outstanding_ar'))}: keep as is, link (Billing SOP)")
                reasons.append(why)
            elif key == "status" and "duplicate_of_account" in fields and proposal["bucket"] == ml.GONE:
                reasons.append(["CRM rule: the duplicate copy is set Inactive"])
            elif key == "chow_current_account":
                reasons.append(["Billing SOP: old account points to the new one"])
            elif key == "duplicate_of_account":
                kept = names.get(new, new)
                street = (account or {}).get("billing_street") or "this address"
                why = [f"Second CRM record of {kept} at {street}" if kept == proposal.get("account_name")
                       else f"{kept} is also in the CRM at {street}: two records, one community",
                       "Kept the record under Bellhaven Senior Living (likely acquired it)" if (by_id or {}).get(new, {}).get("parent_id")
                       and "Bellhaven Senior Living" in (by_id or {}).get(new, {}).get("parent_name", "")
                       else "Kept the record that moves under Bellhaven Senior Living"]
                if proposal.get("needs_decision"):
                    why.append("Which copy to keep is unclear")
                reasons.append(why)
            elif key == "status" and "duplicate_of_account" in fields:
                reasons.append(["CRM rule: the duplicate copy is set Inactive"])
            elif key == "status" and proposal["bucket"] == ml.GONE:
                why = ["Not on the Bellhaven website"]
                if account and (float(account.get("lifetime_revenue") or 0) or float(account.get("outstanding_ar") or 0)):
                    why.append(f"Has billing: revenue {money_text(account.get('lifetime_revenue'))}, "
                               f"AR {money_text(account.get('outstanding_ar'))}")
                reasons.append(why)
            elif key == "status":
                reasons.append(["Website lists it as a current community"])
            else:
                reasons.append([f"From the Bellhaven website"])
    short = {"same street address": "address", "same name": "name", "same ZIP": "ZIP"}
    basis = [short[b] for b in match_basis(proposal) if b in short]
    match = [f"Website match: same {', '.join(basis)}"] if account and website and basis else []
    if not proposal.get("changes"):
        return [{"line": "No change", "evidence": match}]
    items = [{"line": line, "evidence": why} for line, why in zip(lines, reasons)]
    if items and match and proposal["bucket"] != ml.GONE:
        items[0]["evidence"] = match + items[0]["evidence"]
    return items


class Review:
    """Holds the data the pages are built from: website rows, CRM snapshot and the decision store."""

    def __init__(self, data_dir, client, dry_run):
        self.dir, self.client, self.dry_run = Path(data_dir), client, dry_run
        self.store = decisions.DecisionStore(self.dir)
        self.website = ml.read_rows("website_locations.csv", self.dir)
        self.load()

    def load(self):
        self.accounts = ml.read_rows("crm_accounts.csv", self.dir)
        self.contacts = ml.read_rows("crm_contacts.csv", self.dir)
        self.names = {a["account_id"]: a["name"] for a in self.accounts}
        self.by_id = {a["account_id"]: a for a in self.accounts}

    def refresh(self):
        pull_crm.refresh(self.client, self.dir)  # read-only
        self.load()

    def proposals(self):
        found, diagnostics = ml.build_proposals(self.website, self.accounts, self.contacts, self.store.overrides())
        return decisions.annotate(found, self.store), diagnostics

    def find(self, proposal_id):
        found, _ = self.proposals()
        return next((p for p in found if p["proposal_id"] == proposal_id), None)


def create_app(data_dir=DATA_DIR, client=None, dry_run=True):
    app = Flask(__name__)
    app.secret_key = secrets.token_hex(16)
    review = Review(data_dir, client, dry_run)
    app.config["REVIEW"] = review
    app.jinja_env.globals["label"] = lambda value: review.names.get(value, value) if value else ""
    app.jinja_env.globals["change_title"] = lambda proposal: change_title(proposal, review.names)
    app.jinja_env.globals["change_items"] = lambda p: change_items(
        p, review.by_id.get(p["account_id"]),
        next((w for w in review.website if w.get("source_url") == p.get("location_url")), None), review.names, review.by_id)
    app.jinja_env.globals["why_short"] = lambda p: why_short(
        p, review.by_id.get(p["account_id"]),
        next((w for w in review.website if w.get("source_url") == p.get("location_url")), None),
        review.by_id, review.names, len(review.website))
    app.jinja_env.globals["change_lines"] = lambda proposal: change_lines(proposal, review.names)
    app.jinja_env.globals["crm_account"] = lambda account_id: review.by_id.get(account_id) if account_id else None
    app.jinja_env.globals["dry_run"] = dry_run
    app.jinja_env.globals["buckets"] = ml.BUCKETS
    app.jinja_env.globals["field_label"] = lambda key: FIELD_LABELS.get(key, key)

    def get_or_404(proposal_id):
        proposal = review.find(proposal_id)
        if proposal is None:
            flash("That proposal no longer exists. It may already be applied, or the data changed.")
        return proposal

    # ------------------------------------------------------------------ read-only pages
    @app.get("/")
    def index():
        found, diagnostics = review.proposals()
        waiting = [p for p in found if decisions.needs_review(p)]
        bucket, flagged_only = request.args.get("bucket", ""), request.args.get("flagged", "")
        q = request.args.get("q", "").strip().lower()
        queue = [p for p in waiting if (not bucket or p["bucket"] == bucket) and (not flagged_only or p["needs_decision"])
                 and (not q or q in f"{p['location']} {p['account_name']}".lower())]
        applied = [r for r in review.store.all().values() if r["state"] == "applied"]
        counts = {"to_review": len(waiting), "flagged": sum(1 for p in waiting if p["needs_decision"]),
                  "applied": len(applied), "rejected": sum(1 for p in found if p["decision_state"] == "rejected"),
                  "no_change": sum(1 for p in found if not p["action_required"])}
        return render_template(
            "index.html", queue=queue, counts=counts, bucket=bucket, flagged_only=flagged_only, q=q,
            rejected=[p for p in found if p["decision_state"] == "rejected"],
            no_change=[p for p in found if not p["action_required"]])

    @app.get("/review/<path:proposal_id>")
    def review_page(proposal_id):
        proposal = get_or_404(proposal_id)
        if proposal is None:
            return redirect(url_for("index"))
        try:
            checked = writer.plan(review.client, proposal, proposal["decision"])  # reads only
            error = None
        except Exception as problem:  # a failed read must never look like a pass
            checked, error = {"steps": [], "blocked": None}, f"Could not check the live CRM: {problem}"
        account = review.by_id.get(proposal["account_id"])
        website = next((w for w in review.website if w.get("source_url") == proposal.get("location_url")), None)
        contacts = [c for c in review.contacts if account and c.get("account_id") == account["account_id"]]
        return render_template(
            "confirm.html", p=proposal, plan=checked, error=error, account=account, website=website,
            contacts=contacts, current=card(account, review.names) if account else None,
            cards=proposed_cards(proposal, review.by_id, review.names), evidence=evidence_rows(proposal["evidence"]),
            why=why_rows(proposal, account, website, review.by_id, review.names, len(review.website)))

    @app.get("/history")
    def history():
        records = sorted(review.store.all().items(), key=lambda item: item[1]["decided_at"], reverse=True)
        return render_template("history.html", records=records, audit=review.store.audit_tail())

    # ------------------------------------------------------------------ actions
    @app.post("/approve/<path:proposal_id>")
    def approve(proposal_id):
        proposal = get_or_404(proposal_id)
        if proposal is None:
            return redirect(url_for("index"))
        back = redirect(url_for("review_page", proposal_id=proposal_id))
        if not proposal["action_required"] or proposal["decision_state"] in ("applied", "rejected"):
            flash("Nothing to approve: this proposal is already decided or needs no change.")
            return redirect(url_for("index"))
        if proposal["needs_decision"] and not request.form.get("ack"):
            flash("Check the evidence below, then tick the box to confirm.")
            return back
        record = proposal["decision"]
        try:
            result = writer.apply_proposal(
                review.client, proposal, record, review.dry_run,
                progress=lambda refs: review.store.decide(proposal, "partial", refs=refs,
                                                          error="Created the new account; linking not finished."))
        except writer.WriteBlocked as blocked:
            review.store.audit("blocked", proposal_id, reason=str(blocked))
            flash(f"Blocked, nothing was written: {blocked}")
            return back
        except writer.WriteFailed as failure:
            state = "partial" if failure.refs else "failed"
            review.store.decide(proposal, state, refs=failure.refs, error=str(failure))
            flash(f"The write did not finish ({state}): {failure}")
            return redirect(url_for("index"))
        except Exception as problem:  # e.g. the live CRM could not be read before writing
            review.store.audit("blocked", proposal_id, reason=f"check failed: {problem}")
            flash(f"Nothing was written: could not check the live CRM first ({problem}).")
            return back
        if result["dry_run"]:
            review.store.audit("dry_run", proposal_id, steps=len(result["plan"]))
            return render_template("result.html", p=proposal, result=result)
        review.store.decide(proposal, "applied", result=result, refs=result.get("refs", {}))
        warning = ""
        try:
            review.refresh()
        except Exception as problem:
            warning = f" The CRM was written, but refreshing the local copy failed: {problem}"
        verified = "verified in the CRM" if result["verified"] else "WRITTEN, but verification found differences (see History)"
        flash(f"Applied: {change_title(proposal, review.names)} for {proposal['account_name'] or proposal['location']} ({verified}).{warning}")
        return redirect(url_for("index"))

    @app.post("/reject/<path:proposal_id>")
    def reject(proposal_id):
        proposal = get_or_404(proposal_id)
        if proposal and proposal["decision_state"] != "applied":
            review.store.decide(proposal, "rejected", reason=request.form.get("reason", "").strip())
            flash(f"Rejected: {change_title(proposal, review.names)} for {proposal['account_name'] or proposal['location']}")
        return redirect(url_for("index"))

    @app.post("/decide/<path:proposal_id>")
    def decide(proposal_id):
        """The Status dropdown on the queue. Approve goes through exactly the same checks as the detail page;
        a flagged item is sent to its detail page to tick the confirm box instead of being written."""
        choice = request.form.get("decision", "")
        if choice == "approve":
            return approve(proposal_id)
        if choice == "reject":
            return reject(proposal_id)
        return redirect(url_for("index"))

    @app.post("/undo/<path:proposal_id>")
    def undo(proposal_id):
        flash("Rejection undone." if review.store.undo(proposal_id) else "Only a rejection can be undone.")
        return redirect(url_for("index"))

    @app.post("/survivor/<path:proposal_id>")
    def survivor(proposal_id):
        proposal = get_or_404(proposal_id)
        if proposal is None:
            return redirect(url_for("index"))
        choice = request.form.get("account_id", "")
        if choice not in [c["account_id"] for c in proposal["candidates"]]:
            abort(400)
        review.store.set_override(proposal["slug"], choice)
        flash(f"Keeping {review.names.get(choice, choice)} for {proposal['location']}.")
        return redirect(url_for("index"))

    @app.post("/refresh")
    def refresh():
        try:
            review.refresh()
            flash("CRM data refreshed (read-only).")
        except Exception as problem:
            flash(f"Could not refresh: {problem}")
        return redirect(url_for("index"))

    return app


def main():
    parser = argparse.ArgumentParser(description="Bellhaven review app")
    parser.add_argument("--dry-run", action="store_true",
                        help="practice mode: Approve shows what would be sent and writes nothing")
    parser.add_argument("--live", action="store_true", help="(default) approved changes are written to the CRM")
    parser.add_argument("--port", type=int, default=5051)
    args = parser.parse_args()
    for needed in ("website_locations.csv", "crm_accounts.csv", "crm_contacts.csv"):
        if not (DATA_DIR / needed).exists():
            sys.exit(f"Missing data/{needed}. Run scrape_website.py and pull_crm.py first.")
    dry_run = args.dry_run and not args.live
    app = create_app(DATA_DIR, CRMClient(), dry_run=dry_run)
    mode = "DRY RUN: approving sends nothing" if dry_run else "LIVE: approving an item writes it to your CRM copy"
    print(f"\n{mode}\nOpen http://127.0.0.1:{args.port}   (Ctrl+C to stop)\n")
    app.run(host="127.0.0.1", port=args.port, debug=False)


if __name__ == "__main__":
    main()
