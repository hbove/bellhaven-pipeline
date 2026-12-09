"""Local record of what the reviewer decided, plus an audit log.

Files (in data/):
  decisions.json   one entry per proposal id (rejected / applied / failed / partial),
                   plus 'overrides': the survivor the reviewer picked for a duplicate group
  audit_log.jsonl  one line per event (approved, blocked, rejected, written, ...), append-only

This is what makes re-runs safe. The matcher builds proposals fresh every time, and
`annotate()` marks the ones that already have a decision, so they are not shown again.
A rejected proposal comes back only if its content changed since the rejection.
"""
import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"
PENDING_STATES = ("pending", "changed", "failed", "partial")  # still waiting on the reviewer


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fingerprint(proposal):
    """Short hash of what the proposal would do. If it changes, an old rejection no longer applies."""
    parts = [(c["op"], c.get("account_id"), c["fields"]) for c in proposal["changes"]]
    return hashlib.sha1(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:12]


class DecisionStore:
    def __init__(self, directory=DATA_DIR):
        self.directory = Path(directory)
        self.path = self.directory / "decisions.json"
        self.audit_path = self.directory / "audit_log.jsonl"
        self.data = {"decisions": {}, "overrides": {}}
        if self.path.exists():
            self.data.update(json.loads(self.path.read_text(encoding="utf-8")))

    # ----- storage
    def save(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        handle, temp_name = tempfile.mkstemp(dir=self.directory, suffix=".tmp")
        with os.fdopen(handle, "w", encoding="utf-8") as temp:
            json.dump(self.data, temp, indent=2, ensure_ascii=False)
        os.replace(temp_name, self.path)  # replace in one step so a crash never leaves a half-written file

    def audit(self, event, proposal_id=None, **details):
        self.directory.mkdir(parents=True, exist_ok=True)
        line = {"time": now(), "event": event, "proposal_id": proposal_id, **details}
        with open(self.audit_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(line, ensure_ascii=False) + "\n")

    def audit_tail(self, count=40):
        if not self.audit_path.exists():
            return []
        lines = self.audit_path.read_text(encoding="utf-8").strip().split("\n")[-count:]
        return [json.loads(line) for line in reversed(lines) if line]

    # ----- decisions
    def get(self, proposal_id):
        return self.data["decisions"].get(proposal_id)

    def all(self):
        return self.data["decisions"]

    def decide(self, proposal, state, **extra):
        record = {
            "state": state, "decided_at": now(), "fingerprint": fingerprint(proposal),
            "snapshot": {key: proposal.get(key) for key in
                         ("bucket", "location", "account_id", "account_name", "summary", "changes")},
            **extra,
        }
        self.data["decisions"][proposal["proposal_id"]] = record
        self.save()
        self.audit(state, proposal["proposal_id"], summary=proposal["summary"])
        return record

    def undo(self, proposal_id):
        """Only a rejection can be taken back. Applied changes are already in the CRM."""
        record = self.get(proposal_id)
        if record and record["state"] == "rejected":
            del self.data["decisions"][proposal_id]
            self.save()
            self.audit("rejection_undone", proposal_id)
            return True
        return False

    # ----- survivor choices for duplicate groups
    def overrides(self):
        return dict(self.data["overrides"])

    def set_override(self, slug, account_id):
        self.data["overrides"][slug] = account_id
        self.save()
        self.audit("survivor_chosen", None, location=slug, account_id=account_id)


def annotate(proposals, store):
    """Add decision_state and decision to every proposal. Returns the same list."""
    for proposal in proposals:
        record = store.get(proposal["proposal_id"])
        state = "pending"
        if record:
            if record["state"] in ("applied", "failed", "partial"):
                state = record["state"]
            elif record["state"] == "rejected":
                state = "rejected" if record["fingerprint"] == fingerprint(proposal) else "changed"
        proposal["decision_state"], proposal["decision"] = state, record
    return proposals


def needs_review(proposal):
    return proposal["action_required"] and proposal["decision_state"] in PENDING_STATES
