"""Tests for api_client.py and pull_crm.py. Run with:  python3 -m unittest -v

A fake CRM runs on localhost, so no network or real token is needed. It rejects any request
without the right Bearer header, which proves the token is sent on every call.
"""
import http.server
import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import api_client
import pull_crm

TOKEN = "test-token-123"
ACCOUNTS = [{"account_id": f"A{i}", "name": f"Acct {i}", "status": "Active",
             "parent_id": None if i == 0 else "A0",
             "lifetime_revenue": 100 if i == 1 else 0, "outstanding_ar": 5 if i == 1 else 0}
            for i in range(7)]
CONTACTS = [{"contact_id": "C1", "account_id": "A1", "name": "Pat"}]


class FakeCRM(http.server.BaseHTTPRequestHandler):
    auth_headers = []

    def do_GET(self):
        FakeCRM.auth_headers.append(self.headers.get("Authorization"))
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            return self.reply(401, {"detail": "bad token"})
        url, query = urlparse(self.path), parse_qs(urlparse(self.path).query)
        if url.path == "/api/v1/me":
            return self.reply(200, {"name": "tester"})
        if url.path == "/api/v1/accounts":  # wrapped shape, honours page / page_size
            page, size = int(query["page"][0]), int(query["page_size"][0])
            return self.reply(200, {"items": ACCOUNTS[(page - 1) * size: page * size], "total": 7})
        if url.path == "/api/v1/contacts":  # bare-list shape that ignores paging
            return self.reply(200, CONTACTS)
        self.reply(404, {"detail": "nope"})

    def reply(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def log_message(self, *args):
        pass


class ClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.HTTPServer(("127.0.0.1", 0), FakeCRM)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}/api/v1"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def make_client(self, token=TOKEN):
        return api_client.CRMClient(token=token, base_url=self.url, log_file=None, retry_wait=0)

    def test_paging_collects_every_account_once(self):
        accounts = self.make_client().list_all("/accounts", page_size=3)  # 3 + 3 + 1 + empty
        self.assertEqual([a["account_id"] for a in accounts], [f"A{i}" for i in range(7)])

    def test_bare_list_that_ignores_paging_does_not_loop(self):
        self.assertEqual(len(self.make_client().list_all("/contacts")), 1)

    def test_token_is_sent_on_every_request(self):
        FakeCRM.auth_headers.clear()
        client = self.make_client()
        client.get("/me")
        client.list_all("/accounts", page_size=3)
        self.assertGreaterEqual(len(FakeCRM.auth_headers), 5)
        self.assertEqual(set(FakeCRM.auth_headers), {f"Bearer {TOKEN}"})

    def test_wrong_token_raises_clear_error(self):
        with self.assertRaises(api_client.ApiError) as caught:
            self.make_client("wrong").get("/me")
        self.assertIn("401", str(caught.exception))

    def test_missing_token_stops_with_instructions(self):
        import os
        saved = os.environ.pop("BELLHAVEN_TOKEN", None)
        try:
            with self.assertRaises(SystemExit):
                api_client.CRMClient(base_url=self.url, log_file=None)
        finally:
            if saved:
                os.environ["BELLHAVEN_TOKEN"] = saved

    def test_log_never_contains_the_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "calls.log"
            client = api_client.CRMClient(token=TOKEN, base_url=self.url, log_file=log, retry_wait=0)
            client.get("/me")
            text = log.read_text()
            self.assertIn("GET /me 200", text)
            self.assertNotIn(TOKEN, text)

    def test_write_table_creates_csv_and_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            pull_crm.OUT_DIR = Path(tmp)
            columns = pull_crm.write_table(ACCOUNTS, "crm_accounts")
            self.assertIn("parent_id", columns)
            self.assertTrue((Path(tmp) / "crm_accounts.csv").exists())
            self.assertEqual(len(json.loads((Path(tmp) / "crm_accounts.json").read_text())), 7)


if __name__ == "__main__":
    unittest.main()
