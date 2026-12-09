"""Tests for scrape_website.py. Run with:  python3 -m unittest -v

The HTML below mirrors the real site's structure (checked in Chrome on 2026-12-09).
The end-to-end test serves a tiny fake copy of the site on localhost, so it needs no network.
"""
import http.server
import tempfile
import threading
import unittest
from pathlib import Path

import scrape_website as sw

DIRECTORY_PAGE_1 = """
<html><body><div class="wrap">
<div class="card"><h3><a href="/communities/bellhaven-meadows-of-findlay">Bellhaven Meadows of Findlay</a></h3>
<div class="city">Findlay, OH</div><div><span class="badge">Assisted Living</span></div></div>
<div class="card"><h3><a href="/communities/bellhaven-of-owosso">Bellhaven of Owosso</a></h3>
<div class="city">Owosso, MI</div><div><span class="badge">Short-Term Rehabilitation &amp; Nursing</span></div></div>
<p>Page 1 of 2 <a href="/communities?page=2">Next &rarr;</a></p></div></body></html>"""

DIRECTORY_PAGE_2 = """
<html><body><div class="wrap">
<div class="card"><h3><a href="/communities/bellhaven-of-owosso">Bellhaven of Owosso</a></h3>
<div class="city">Owosso, MI</div><div><span class="badge">Short-Term Rehabilitation &amp; Nursing</span></div></div>
<div class="card"><h3><a href="/communities/the-arbors-at-bellhaven-dayton">The Arbors at Bellhaven - Dayton</a></h3>
<div class="city">Dayton, OH</div><div><span class="badge">Memory Support</span></div></div>
<p>Page 2 of 2</p></div></body></html>"""


def detail_page(name, street, city_line, care, phone="(555) 010-0000"):
    badges = "".join(f'<span class="badge">{c}</span>' for c in care)
    return f"""<html><body><div class="wrap"><h1>{name}</h1><dl class="detail">
<dt>Address</dt><dd>{street}<br>{city_line}</dd>
<dt>Care Offerings</dt><dd>{badges}</dd>
<dt>Administrator</dt><dd>Sam Pruitt</dd><dt>Phone</dt><dd>{phone}</dd></dl></div></body></html>"""


HOME_PAGE = """<html><body><p>Bellhaven operates 4 communities.</p>
<a href="/communities">Our Communities</a><a href="/about">About</a>
<a href="/communities/hidden-hollow">Hidden Hollow</a></body></html>"""
ABOUT_PAGE = """<html><body><p>About us</p>
<a href="/communities/bellhaven-of-owosso">Owosso</a></body></html>"""

PAGES = {
    "/": HOME_PAGE,
    "/about": ABOUT_PAGE,
    "/communities/hidden-hollow": detail_page(
        "Hidden Hollow", "9 Quiet Ln", "Findlay, OH 45840", ["Assisted Living"]),
    "/communities": DIRECTORY_PAGE_1,
    "/communities?page=2": DIRECTORY_PAGE_2,
    "/communities/bellhaven-meadows-of-findlay": detail_page(
        "Bellhaven Meadows of Findlay", "1800 N Blanchard St", "Findlay, OH 45840",
        ["Assisted Living", "Memory Support"], "(231) 533-2969"),
    "/communities/bellhaven-of-owosso": detail_page(
        "Bellhaven of Owosso", "500 Main St", "Owosso, MI 48867",
        ["Short-Term Rehabilitation &amp; Nursing"]),
    "/communities/the-arbors-at-bellhaven-dayton": detail_page(
        "The Arbors at Bellhaven - Dayton", "2210 Salem Ave", "Dayton, OH 45406",
        ["Memory Support"]),
}


class FakeSite(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = PAGES.get(self.path)
        self.send_response(200 if body else 404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write((body or "not found").encode())

    def log_message(self, *args):
        pass


class ParsingTests(unittest.TestCase):
    def test_address_split(self):
        self.assertEqual(
            sw.parse_address(["1800 N Blanchard St", "Findlay, OH 45840"]),
            {"street": "1800 N Blanchard St", "city": "Findlay", "state": "OH", "zip": "45840"})

    def test_address_unexpected_format_is_kept_not_lost(self):
        result = sw.parse_address(["PO Box 5", "somewhere odd"])
        self.assertEqual(result["street"], "PO Box 5, somewhere odd")
        self.assertEqual(result["zip"], "")

    def test_detail_page(self):
        row = sw.parse_detail(PAGES["/communities/bellhaven-meadows-of-findlay"], "http://x/y")
        self.assertEqual(row["name"], "Bellhaven Meadows of Findlay")
        self.assertEqual(row["street"], "1800 N Blanchard St")
        self.assertEqual((row["city"], row["state"], row["zip"]), ("Findlay", "OH", "45840"))
        self.assertEqual(row["care_offerings"], ["Assisted Living", "Memory Support"])
        self.assertEqual(row["phone"], "(231) 533-2969")

    def test_directory_page_and_next_link(self):
        cards, next_url = sw.parse_directory(DIRECTORY_PAGE_1, "http://site/communities")
        self.assertEqual(len(cards), 2)
        self.assertEqual(cards[0]["url"], "http://site/communities/bellhaven-meadows-of-findlay")
        self.assertEqual(next_url, "http://site/communities?page=2")
        _, last_next = sw.parse_directory(DIRECTORY_PAGE_2, "http://site/communities?page=2")
        self.assertIsNone(last_next)

    def test_check_row_flags_disagreement(self):
        row = sw.parse_detail(PAGES["/communities/bellhaven-of-owosso"], "u")
        card = {"name": "Bellhaven of Owosso", "city_state": "Owosso, OH", "badges": []}
        self.assertTrue(any("directory says" in p for p in sw.check_row(row, card)))


class EndToEndTest(unittest.TestCase):
    def test_full_scrape_against_fake_site(self):
        server = http.server.HTTPServer(("127.0.0.1", 0), FakeSite)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        sw.BASE_URL = f"http://127.0.0.1:{server.server_port}"
        sw.REQUEST_DELAY_SECONDS = 0
        try:
            rows, page_count, problems, failures, notes = sw.scrape()
        finally:
            server.shutdown()
        self.assertEqual(page_count, 2)
        self.assertEqual(len(rows), 4, "Owosso appears on several pages and must count once")
        self.assertEqual(notes["not_in_directory"], ["Hidden Hollow"],
                         "a community linked only from the home page must be found and reported")
        self.assertEqual(notes["stated_count"], 4)
        self.assertEqual([r["name"] for r in rows],
                         sorted([r["name"] for r in rows], key=str.lower))
        self.assertEqual(failures, [])
        self.assertEqual(problems, {})

        with tempfile.TemporaryDirectory() as tmp:
            sw.OUT_DIR = Path(tmp)
            sw.write_outputs(rows, page_count, notes)
            csv_text = (Path(tmp) / "website_locations.csv").read_text()
            self.assertIn("Assisted Living; Memory Support", csv_text)
            self.assertTrue((Path(tmp) / "website_locations.json").exists())


if __name__ == "__main__":
    unittest.main()
