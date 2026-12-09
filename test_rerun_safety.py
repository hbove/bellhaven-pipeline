"""Re-run safety for the daily pipeline (run_pipeline.py). Run with:  python3 -m unittest -v

The whole pipeline runs against a fake CRM on localhost and a fake website, several times in a row,
with approvals and rejections in between. Nothing here touches the real website or CRM.
"""
import copy
import http.server
import json
import tempfile
import threading
import unittest
from pathlib import Path

import api_client
import decisions
import match_locations as m
import run_pipeline
import writer
from test_match_locations import PARENTS, account, site
from test_review import TOKEN, FakeCRM

WEBSITE = [
    site("Bellhaven of Alpha", "1 Alpha St", "Alphaville", "OH", "44001"),   # wrong parent: fix
    site("Bellhaven of Gamma", "3 Gamma St", "Gammaville", "OH", "44003"),   # no account: create
    site("Bellhaven of Delta", "4 Delta St", "Deltaville", "OH", "44004"),   # two records: duplicate
    site("Bellhaven of Echo", "5 Echo St", "Echoville", "OH", "44005"),      # already right
]
ACCOUNTS = [
    account("ALPHA", "Bellhaven of Alpha", "1 Alpha St", "Alphaville", "OH", "44001", parent="P-CT"),
    account("D1", "Bellhaven of Delta", "4 Delta St", "Deltaville", "OH", "44004"),
    account("D2", "Delta Care Center", "4 Delta Street", "Deltaville", "OH", "44004", parent="P-CT"),
    account("ECHO", "Bellhaven of Echo", "5 Echo St", "Echoville", "OH", "44005"),
    account("GONE", "Bellhaven of Zeta", "9 Zeta St", "Zetaville", "OH", "44009"),
]


def fake_scrape(rows, stated=None, failures=()):
    def scrape():
        out = []
        for row in rows:
            r = dict(row)
            r["care_offerings"] = [c for c in r["care_offerings"].split("; ") if c]
            out.append(r)
        return out, 1, {}, list(failures), {"stated_count": stated, "not_in_directory": []}
    return scrape


class RerunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.crm = FakeCRM(PARENTS + ACCOUNTS)
        self.server = http.server.HTTPServer(("127.0.0.1", 0), self.crm.handler())
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.client = api_client.CRMClient(token=TOKEN, base_url=f"http://127.0.0.1:{self.server.server_port}/api/v1",
                                           log_file=self.dir / "calls.log", retry_wait=0)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def run_once(self, website=WEBSITE, **scrape_args):
        code, summary = run_pipeline.run(self.dir, self.client, fake_scrape(website, **scrape_args))
        return code, summary

    def pending(self):
        return {p["proposal_id"]: p for p in json.loads((self.dir / "proposals.json").read_text())["proposals"]
                if decisions.needs_review(p)}

    # ---------------------------------------------------------------- the core promise
    def test_second_run_proposes_nothing_new(self):
        code, first = self.run_once()
        self.assertEqual(code, 0)
        self.assertTrue(first["proposals"]["new_today"])
        ids_first = set(self.pending())
        code, second = self.run_once()
        self.assertEqual(code, 0)
        self.assertEqual(second["proposals"]["new_today"], [], "the same proposals are not 'new' again")
        self.assertEqual(set(self.pending()), ids_first, "stable ids: the same items, not duplicates")

    def test_pipeline_never_writes_to_the_crm(self):
        for _ in range(3):
            self.run_once()
        self.assertEqual(self.crm.writes, [])

    def test_approved_items_are_not_proposed_again(self):
        self.run_once()
        store = decisions.DecisionStore(self.dir)
        for proposal in list(self.pending().values()):
            if proposal["needs_decision"]:
                continue
            result = writer.apply_proposal(self.client, proposal, None, dry_run=False)
            store.decide(proposal, "applied", result=result, refs=result.get("refs", {}))
        approved = {pid for pid, rec in store.all().items() if rec["state"] == "applied"}
        self.assertTrue(approved)
        code, summary = self.run_once()
        self.assertEqual(code, 0)
        self.assertFalse(approved & set(self.pending()), "an approved item came back")
        self.assertEqual(summary["proposals"]["new_today"], [])

    def test_applied_changes_hold_even_without_the_decisions_file(self):
        """Layer 1: the CRM itself remembers. Delete decisions.json and nothing applied comes back."""
        self.run_once()
        store = decisions.DecisionStore(self.dir)
        for proposal in self.pending().values():
            if not proposal["needs_decision"]:
                writer.apply_proposal(self.client, proposal, None, dry_run=False)
        (self.dir / "decisions.json").unlink(missing_ok=True)
        self.run_once()
        left = self.pending()
        self.assertFalse(any(p["bucket"] in (m.FIX, m.DUP, m.NEW) for p in left), list(left))

    def test_rejected_item_stays_hidden_until_its_facts_change(self):
        self.run_once()
        alpha = next(p for p in self.pending().values() if p["location"] == "Bellhaven of Alpha")
        decisions.DecisionStore(self.dir).decide(alpha, "rejected", reason="not sure")
        self.run_once()
        self.run_once()
        self.assertNotIn(alpha["proposal_id"], self.pending(), "a rejected item came back unchanged")
        self.crm.accounts["ALPHA"]["billing_zip"] = "44999"      # the CRM record changes
        code, summary = self.run_once()
        self.assertIn(alpha["proposal_id"], self.pending())
        self.assertIn(alpha["proposal_id"], summary["proposals"]["changed_since_rejected"])

    # ---------------------------------------------------------------- bad days do not create bad proposals
    def test_partial_website_stops_and_keeps_yesterdays_data(self):
        self.run_once(stated=4)
        before = (self.dir / "proposals.json").read_text()
        code, summary = self.run_once(website=WEBSITE[:1], stated=4)   # site only half loads
        self.assertEqual(code, 2)
        self.assertIn("home page says 4", summary["reason"])
        self.assertEqual((self.dir / "proposals.json").read_text(), before)
        self.assertEqual(len(m.read_rows("website_locations.csv", self.dir)), 4)

    def test_sudden_drop_without_a_stated_count_also_stops(self):
        self.run_once()
        code, summary = self.run_once(website=WEBSITE[:2])
        self.assertEqual(code, 2)
        self.assertIn("partial outage", summary["reason"])

    def test_fetch_failure_stops(self):
        code, summary = self.run_once(failures=["https://site/communities/x: timeout"])
        self.assertEqual(code, 2)
        self.assertFalse((self.dir / "proposals.json").exists())

    def test_website_down_stops_instead_of_crashing(self):
        self.run_once()
        before = (self.dir / "proposals.json").read_text()

        def down():
            raise RuntimeError("could not fetch https://site/communities: connection refused")
        code, summary = run_pipeline.run(self.dir, self.client, down)
        self.assertEqual(code, 2)
        self.assertIn("could not be read", summary["reason"])
        self.assertEqual((self.dir / "proposals.json").read_text(), before)
        self.assertFalse((self.dir / run_pipeline.LOCK_NAME).exists())

    def test_crm_failure_stops_and_keeps_yesterdays_crm_files(self):
        self.run_once()
        before = (self.dir / "crm_accounts.csv").read_text()
        self.client.session.headers["Authorization"] = "Bearer wrong"
        code, summary = self.run_once()
        self.assertEqual(code, 2)
        self.assertIn("CRM", summary["reason"])
        self.assertEqual((self.dir / "crm_accounts.csv").read_text(), before)

    def test_overlapping_runs_are_skipped(self):
        (self.dir / run_pipeline.LOCK_NAME).write_text("123")
        code, summary = self.run_once()
        self.assertEqual(code, 3)
        self.assertEqual(summary["status"], "skipped")

    def test_lock_is_released_after_a_stopped_run(self):
        self.run_once(failures=["boom"])
        self.assertFalse((self.dir / run_pipeline.LOCK_NAME).exists())
        self.assertEqual(self.run_once()[0], 0)

    def test_each_run_leaves_a_summary_file(self):
        self.run_once()
        files = list((self.dir / "runs").glob("*.json"))
        self.assertEqual(len(files), 1)
        self.assertEqual(json.loads(files[0].read_text())["status"], "ok")


if __name__ == "__main__":
    unittest.main()
