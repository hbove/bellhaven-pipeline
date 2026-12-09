"""Tests for decisions.py, writer.py and app.py. Run with:  python3 -m unittest -v

A fake CRM on localhost records every write it receives, so the tests can prove what was
(and was not) sent. Nothing here touches the real assessment API.
"""
import copy
import csv
import http.server
import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import api_client
import app as review_app
import decisions
import match_locations as m
import writer
from test_match_locations import BH, PARENTS, account, site

TOKEN = "test-token"


class FakeCRM:
    """In-memory CRM plus the HTTP handler that serves it."""

    def __init__(self, accounts):
        self.accounts = {a["account_id"]: dict(a) for a in accounts}
        self.contacts = []
        self.writes = []          # (method, path, body)
        self.fail_post = False
        self.post_calls = 0

    def handler(self):
        crm = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def reply(self, status, body):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def authed(self):
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    self.reply(401, {"detail": "bad token"})
                    return False
                return True

            def body(self):
                return json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")

            def do_GET(self):
                if not self.authed():
                    return
                url = urlparse(self.path)
                parts = url.path.rstrip("/").split("/")
                if parts[-1] == "accounts":
                    items = list(crm.accounts.values())
                    q = parse_qs(url.query).get("q")
                    if q:
                        items = [a for a in items if q[0].lower() in a["name"].lower()]
                    page = int(parse_qs(url.query).get("page", ["1"])[0])
                    size = int(parse_qs(url.query).get("page_size", ["50"])[0])
                    return self.reply(200, {"items": items[(page - 1) * size: page * size]})
                if parts[-1] == "contacts":
                    page = int(parse_qs(url.query).get("page", ["1"])[0])
                    size = int(parse_qs(url.query).get("page_size", ["50"])[0])
                    return self.reply(200, {"items": crm.contacts[(page - 1) * size: page * size]})
                if parts[-2] == "accounts" and parts[-1] in crm.accounts:
                    return self.reply(200, crm.accounts[parts[-1]])
                self.reply(404, {"detail": "not found"})

            def do_PATCH(self):
                if not self.authed():
                    return
                account_id, body = self.path.rstrip("/").split("/")[-1], self.body()
                crm.writes.append(("PATCH", self.path, body))
                if account_id not in crm.accounts:
                    return self.reply(404, {"detail": "not found"})
                crm.accounts[account_id].update(body)
                self.reply(200, crm.accounts[account_id])

            def do_POST(self):
                if not self.authed():
                    return
                body = self.body()
                crm.post_calls += 1
                if crm.fail_post:
                    return self.reply(500, {"detail": "boom"})
                crm.writes.append(("POST", self.path, body))
                new_id = f"NEW{len(crm.accounts)}"
                crm.accounts[new_id] = {"account_id": new_id, "chow_current_account": "",
                                        "duplicate_of_account": "", "lifetime_revenue": "0",
                                        "outstanding_ar": "0", "note": "", **body}
                self.reply(201, crm.accounts[new_id])

            def log_message(self, *args):
                pass
        return Handler


def write_csv(path, rows):
    keys = list(rows[0].keys()) if rows else []
    with open(path, "w", newline="") as handle:
        out = csv.DictWriter(handle, fieldnames=keys)
        out.writeheader()
        out.writerows(rows)


WEBSITE = [
    site("Bellhaven of Alpha", "1 Alpha St", "Alphaville", "OH", "44001"),   # wrong parent, no billing: fix
    site("Bellhaven of Beta", "2 Beta St", "Betaville", "OH", "44002"),     # wrong parent, has billing: CHOW
    site("Bellhaven of Gamma", "3 Gamma St", "Gammaville", "OH", "44003"),  # no account: create
    site("Bellhaven of Delta", "4 Delta St", "Deltaville", "OH", "44004"),  # two accounts, both billed: flagged
]
ACCOUNTS = [
    account("ALPHA", "Bellhaven of Alpha", "1 Alpha St", "Alphaville", "OH", "44001", parent="P-CT"),
    account("BETA", "Bellhaven of Beta", "2 Beta St", "Betaville", "OH", "44002", parent="P-CT", rev="5000", ar="300"),
    account("GONE", "Bellhaven of Zeta", "9 Zeta St", "Zetaville", "OH", "44009"),
    account("D1", "Bellhaven of Delta", "4 Delta St", "Deltaville", "OH", "44004", rev="100"),
    account("D2", "Bellhaven of Delta", "4 Delta St", "Deltaville", "OH", "44004", rev="200"),
]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.crm = FakeCRM(PARENTS + ACCOUNTS)
        self.server = http.server.HTTPServer(("127.0.0.1", 0), self.crm.handler())
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.client = api_client.CRMClient(token=TOKEN, base_url=f"http://127.0.0.1:{self.server.server_port}/api/v1",
                                           log_file=self.dir / "calls.log", retry_wait=0)
        write_csv(self.dir / "website_locations.csv", WEBSITE)
        self.snapshot()

    def snapshot(self):
        write_csv(self.dir / "crm_accounts.csv", list(self.crm.accounts.values()))
        write_csv(self.dir / "crm_contacts.csv",
                  [{"contact_id": "C1", "account_id": "ALPHA", "name": "Pat", "title": "", "email": "", "phone": "",
                    "is_active": "True", "created_by_candidate": "False", "updated_at": ""}])

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def make_app(self, dry_run=True):
        flask_app = review_app.create_app(self.dir, self.client, dry_run=dry_run)
        flask_app.config["TESTING"] = True
        self.review = flask_app.config["REVIEW"]
        return flask_app.test_client()

    def proposal(self, bucket=None, location=None):
        found, _ = self.review.proposals()
        for p in found:
            if (bucket is None or p["bucket"] == bucket) and (location is None or p["location"] == location):
                return p
        self.fail(f"no proposal for {bucket} / {location}")


class WriterTests(Base):
    def setUp(self):
        super().setUp()
        self.make_app()

    def test_dry_run_sends_no_writes(self):
        p = self.proposal(m.FIX, "Bellhaven of Alpha")
        result = writer.apply_proposal(self.client, p, None, dry_run=True)
        self.assertTrue(result["dry_run"])
        self.assertEqual(self.crm.writes, [])
        self.assertTrue(result["plan"])

    def test_live_fix_sends_one_patch_and_verifies(self):
        p = self.proposal(m.FIX, "Bellhaven of Alpha")
        result = writer.apply_proposal(self.client, p, None, dry_run=False)
        self.assertEqual([w[0] for w in self.crm.writes], ["PATCH"])
        self.assertEqual(self.crm.writes[0][2]["parent_id"], BH)
        self.assertTrue(result["verified"])
        self.assertEqual(self.crm.accounts["ALPHA"]["parent_id"], BH)

    def test_drift_blocks_the_write(self):
        p = self.proposal(m.FIX, "Bellhaven of Alpha")
        self.crm.accounts["ALPHA"]["parent_id"] = "SOMEONE-ELSE"  # someone edited it after the proposal
        with self.assertRaises(writer.WriteBlocked):
            writer.apply_proposal(self.client, p, None, dry_run=False)
        self.assertEqual(self.crm.writes, [])

    def test_billing_rule_blocks_a_direct_reparent(self):
        p = self.proposal(m.FIX, "Bellhaven of Alpha")
        bad = copy.deepcopy(p)
        bad["changes"][0]["account_id"] = "BETA"  # BETA has revenue and AR
        bad["changes"][0]["before"] = {k: self.crm.accounts["BETA"].get(k) for k in bad["changes"][0]["before"]}
        with self.assertRaises(writer.WriteBlocked):
            writer.apply_proposal(self.client, bad, None, dry_run=False)
        self.assertEqual(self.crm.writes, [])

    def test_field_outside_the_allowed_list_is_blocked(self):
        p = copy.deepcopy(self.proposal(m.FIX, "Bellhaven of Alpha"))
        p["changes"][0]["fields"]["lifetime_revenue"] = "999999"
        with self.assertRaises(writer.WriteBlocked):
            writer.apply_proposal(self.client, p, None, dry_run=False)
        self.assertEqual(self.crm.writes, [])

    def test_invalid_status_is_blocked(self):
        p = copy.deepcopy(self.proposal(m.FIX, "Bellhaven of Alpha"))
        p["changes"][0]["fields"]["status"] = "Deleted"
        with self.assertRaises(writer.WriteBlocked):
            writer.apply_proposal(self.client, p, None, dry_run=False)

    def test_chow_creates_then_links_old_account(self):
        p = self.proposal(m.FIX, "Bellhaven of Beta")
        self.assertEqual([c["op"] for c in p["changes"]], ["create_account", "update_account"])
        result = writer.apply_proposal(self.client, p, None, dry_run=False)
        self.assertEqual([w[0] for w in self.crm.writes], ["POST", "PATCH"])
        new_id = result["refs"]["new_account"]
        self.assertEqual(self.crm.accounts["BETA"]["chow_current_account"], new_id)
        self.assertEqual(self.crm.accounts["BETA"]["parent_id"], "P-CT")  # old account's parent untouched
        self.assertEqual(self.crm.accounts[new_id]["parent_id"], BH)
        self.assertTrue(result["verified"])

    def test_chow_resumes_without_a_second_post(self):
        p = self.proposal(m.FIX, "Bellhaven of Beta")
        self.crm.accounts["NEWX"] = {"account_id": "NEWX", "name": "x", "parent_id": BH, "status": "Active"}
        record = {"refs": {"new_account": "NEWX"}}
        writer.apply_proposal(self.client, p, record, dry_run=False)
        self.assertEqual([w[0] for w in self.crm.writes], ["PATCH"])
        self.assertEqual(self.crm.accounts["BETA"]["chow_current_account"], "NEWX")

    def test_create_blocked_if_same_account_already_exists(self):
        p = self.proposal(m.NEW, "Bellhaven of Gamma")
        self.crm.accounts["EXIST"] = account("EXIST", "Bellhaven of Gamma", "3 Gamma St", "Gammaville", "OH", "44003")
        with self.assertRaises(writer.WriteBlocked):
            writer.apply_proposal(self.client, p, None, dry_run=False)
        self.assertEqual(self.crm.writes, [])

    def test_create_new_account(self):
        p = self.proposal(m.NEW, "Bellhaven of Gamma")
        result = writer.apply_proposal(self.client, p, None, dry_run=False)
        self.assertEqual(self.crm.writes[0][0], "POST")
        self.assertTrue(result["verified"])

    def test_post_failure_is_not_retried(self):
        p = self.proposal(m.NEW, "Bellhaven of Gamma")
        self.crm.fail_post = True
        with self.assertRaises(writer.WriteFailed):
            writer.apply_proposal(self.client, p, None, dry_run=False)
        self.assertEqual(self.crm.post_calls, 1)


class DecisionTests(Base):
    def setUp(self):
        super().setUp()
        self.make_app()

    def test_fingerprint_changes_when_proposal_changes(self):
        p = self.proposal(m.FIX, "Bellhaven of Alpha")
        changed = copy.deepcopy(p)
        changed["changes"][0]["fields"]["parent_id"] = "other"
        self.assertNotEqual(decisions.fingerprint(p), decisions.fingerprint(changed))

    def test_rejected_stays_hidden_until_it_changes(self):
        store = self.review.store
        p = self.proposal(m.FIX, "Bellhaven of Alpha")
        store.decide(p, "rejected", reason="no")
        self.assertEqual(self.proposal(m.FIX, "Bellhaven of Alpha")["decision_state"], "rejected")
        self.assertFalse(decisions.needs_review(self.proposal(m.FIX, "Bellhaven of Alpha")))
        self.crm.accounts["ALPHA"]["billing_zip"] = "99999"  # the facts change
        self.snapshot()
        self.review.load()
        again = [x for x in self.review.proposals()[0] if x["location"] == "Bellhaven of Alpha"][0]
        self.assertTrue(decisions.needs_review(again))

    def test_undo_only_works_on_rejections(self):
        store = self.review.store
        p = self.proposal(m.FIX, "Bellhaven of Alpha")
        store.decide(p, "applied")
        self.assertFalse(store.undo(p["proposal_id"]))
        store.decide(p, "rejected")
        self.assertTrue(store.undo(p["proposal_id"]))

    def test_decisions_survive_a_restart(self):
        p = self.proposal(m.FIX, "Bellhaven of Alpha")
        self.review.store.decide(p, "rejected")
        again = decisions.DecisionStore(self.dir)
        self.assertEqual(again.get(p["proposal_id"])["state"], "rejected")


class AppTests(Base):
    def test_pages_load_and_never_write(self):
        web = self.make_app(dry_run=False)
        for path in ("/", "/history"):
            self.assertEqual(web.get(path).status_code, 200)
        p = self.proposal(m.FIX, "Bellhaven of Alpha")
        self.assertEqual(web.get(f"/review/{p['proposal_id']}").status_code, 200)
        self.assertEqual(self.crm.writes, [])

    def test_dry_run_approve_sends_nothing_and_records_nothing(self):
        web = self.make_app(dry_run=True)
        p = self.proposal(m.FIX, "Bellhaven of Alpha")
        response = web.post(f"/approve/{p['proposal_id']}")
        self.assertIn(b"nothing was sent", response.data)
        self.assertEqual(self.crm.writes, [])
        self.assertIsNone(self.review.store.get(p["proposal_id"]))

    def test_live_approve_writes_once_then_hides_it(self):
        web = self.make_app(dry_run=False)
        p = self.proposal(m.FIX, "Bellhaven of Alpha")
        web.post(f"/approve/{p['proposal_id']}")
        self.assertEqual(len(self.crm.writes), 1)
        web.post(f"/approve/{p['proposal_id']}")   # double-click / replay
        self.assertEqual(len(self.crm.writes), 1)
        found, _ = self.review.proposals()
        self.assertFalse([x for x in found if x["location"] == "Bellhaven of Alpha" and decisions.needs_review(x)])
        self.assertEqual(self.review.store.get(p["proposal_id"])["state"], "applied")

    def test_flagged_item_needs_the_checkbox(self):
        web = self.make_app(dry_run=False)
        p = self.proposal(m.DUP, "Bellhaven of Delta")
        self.assertTrue(p["needs_decision"])
        web.post(f"/approve/{p['proposal_id']}")                 # no checkbox
        self.assertEqual(self.crm.writes, [])
        web.post(f"/approve/{p['proposal_id']}", data={"ack": "1"})
        self.assertEqual(len(self.crm.writes), 1)
        body = self.crm.writes[0][2]
        self.assertEqual(body["status"], "Inactive")
        self.assertEqual(body["duplicate_of_account"], "D1")
        self.assertEqual(self.crm.accounts["D2"]["status"], "Inactive")
        self.assertEqual(self.crm.accounts["D1"]["status"], "Active")

    def test_choosing_the_other_survivor_swaps_the_loser(self):
        web = self.make_app(dry_run=False)
        p = self.proposal(m.DUP, "Bellhaven of Delta")
        web.post(f"/survivor/{p['proposal_id']}", data={"account_id": "D2"})
        self.assertEqual(self.crm.writes, [])                    # choosing writes nothing
        swapped = self.proposal(m.DUP, "Bellhaven of Delta")
        self.assertEqual(swapped["changes"][0]["account_id"], "D1")
        self.assertEqual(swapped["changes"][0]["fields"]["duplicate_of_account"], "D2")

    def test_survivor_must_be_one_of_the_candidates(self):
        web = self.make_app()
        p = self.proposal(m.DUP, "Bellhaven of Delta")
        self.assertEqual(web.post(f"/survivor/{p['proposal_id']}", data={"account_id": "ALPHA"}).status_code, 400)

    def test_reject_and_undo(self):
        web = self.make_app()
        p = self.proposal(m.FIX, "Bellhaven of Alpha")
        web.post(f"/reject/{p['proposal_id']}", data={"reason": "not sure"})
        self.assertEqual(self.review.store.get(p["proposal_id"])["state"], "rejected")
        web.post(f"/undo/{p['proposal_id']}")
        self.assertIsNone(self.review.store.get(p["proposal_id"]))
        self.assertEqual(self.crm.writes, [])

    def test_unknown_proposal_does_not_crash(self):
        web = self.make_app(dry_run=False)
        self.assertEqual(web.post("/approve/nope:nothing", follow_redirects=True).status_code, 200)
        self.assertEqual(self.crm.writes, [])

    def test_a_blocked_write_leaves_the_crm_alone(self):
        web = self.make_app(dry_run=False)
        p = self.proposal(m.FIX, "Bellhaven of Alpha")
        self.crm.accounts["ALPHA"]["parent_id"] = "SOMEONE-ELSE"
        web.post(f"/approve/{p['proposal_id']}", follow_redirects=True)
        self.assertEqual(self.crm.writes, [])
        self.assertIsNone(self.review.store.get(p["proposal_id"]))

    def test_status_dropdown_approve_and_reject(self):
        web = self.make_app(dry_run=False)
        p = self.proposal(m.FIX, "Bellhaven of Alpha")
        web.post(f"/decide/{p['proposal_id']}", data={"decision": "approve"})
        self.assertEqual(len(self.crm.writes), 1)
        self.assertEqual(self.review.store.get(p["proposal_id"])["state"], "applied")
        g = self.proposal(m.NEW, "Bellhaven of Gamma")
        web.post(f"/decide/{g['proposal_id']}", data={"decision": "reject"})
        self.assertEqual(self.review.store.get(g["proposal_id"])["state"], "rejected")
        self.assertEqual(len(self.crm.writes), 1)

    def test_status_dropdown_cannot_approve_a_flagged_item(self):
        web = self.make_app(dry_run=False)
        p = self.proposal(m.DUP, "Bellhaven of Delta")
        response = web.post(f"/decide/{p['proposal_id']}", data={"decision": "approve"})
        self.assertEqual(self.crm.writes, [])
        self.assertIn("/review/", response.headers["Location"])

    def test_status_dropdown_blank_choice_does_nothing(self):
        web = self.make_app(dry_run=False)
        p = self.proposal(m.FIX, "Bellhaven of Alpha")
        web.post(f"/decide/{p['proposal_id']}", data={"decision": ""})
        self.assertEqual(self.crm.writes, [])
        self.assertIsNone(self.review.store.get(p["proposal_id"]))


if __name__ == "__main__":
    unittest.main()
