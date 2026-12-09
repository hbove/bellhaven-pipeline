#!/usr/bin/env python3
"""Step 1 of the Bellhaven pipeline: scrape every community from the public website.

What it does
  1. Walks the /communities directory (all pages) and also reads the home and About pages,
     collecting every community link. A community can be linked from the home page yet missing
     from the directory (Findlay is), so the directory alone is not enough.
  2. Opens each community page and pulls name, street, city, state, zip, care offerings
     (plus phone and administrator, which the page shows and matching may use later).
  3. Cross-checks each detail page against its directory card and flags disagreements.
  4. Writes data/website_locations.csv and data/website_locations.json.

Safe to re-run: it only reads the website, and output is sorted so identical data
produces identical files. The website is public, so no API token is used here.

Usage:  python3 scrape_website.py
Config: BELLHAVEN_SITE_URL overrides the site address (defaults to the assessment site).
"""
import csv
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

BASE_URL = os.environ.get(
    "BELLHAVEN_SITE_URL", "https://analyst-assessment-production.up.railway.app"
).rstrip("/")
OUT_DIR = Path(__file__).resolve().parent / "data"
REQUEST_DELAY_SECONDS = 0.3  # be polite to the server
MAX_DIRECTORY_PAGES = 50  # safety stop so a pagination bug can never loop forever
FIELDS = ["name", "street", "city", "state", "zip", "care_offerings", "phone",
          "administrator", "source_url"]

# "Findlay, OH 45840"  ->  city, state, zip
CITY_STATE_ZIP = re.compile(r"^(?P<city>.+?),\s*(?P<state>[A-Za-z]{2})\s+(?P<zip>\d{5}(?:-\d{4})?)$")
COMMUNITY_LINK = re.compile(r"^/communities/[^/?#]+/?$")  # a community page, not the directory itself
STATED_COUNT = re.compile(r"(\d+)\s+communities", re.I)  # e.g. "operates 35 communities"
EXTRA_PAGES = ("/", "/about")  # pages besides the directory that may link to communities


# --------------------------------------------------------------------------- fetching
def fetch(session, url, tries=3):
    """GET a page as text. Retries on network errors and 5xx; fails loudly otherwise."""
    last_error = None
    for attempt in range(1, tries + 1):
        try:
            response = session.get(url, timeout=20)
            if response.status_code >= 500:
                raise requests.HTTPError(f"{response.status_code} from server")
            response.raise_for_status()
            return response.text
        except requests.RequestException as error:
            last_error = error
            time.sleep(attempt)  # wait 1s, 2s, 3s between attempts
    raise RuntimeError(f"could not fetch {url}: {last_error}")


# --------------------------------------------------------------------------- parsing
def parse_directory(html, page_url):
    """Return (cards, next_page_url). A card is one community tile on the directory."""
    soup = BeautifulSoup(html, "html.parser")
    cards = []
    for card in soup.select("div.card"):
        link = card.select_one("h3 a[href]")
        if not link:
            continue
        city_state = card.select_one(".city")
        cards.append({
            "name": link.get_text(strip=True),
            "url": urljoin(page_url, link["href"]),
            "city_state": city_state.get_text(strip=True) if city_state else "",
            "badges": [b.get_text(strip=True) for b in card.select(".badge")],
        })
    next_link = next(
        (a for a in soup.find_all("a", href=True) if "next" in a.get_text().lower()), None
    )
    return cards, (urljoin(page_url, next_link["href"]) if next_link else None)


def parse_address(address_lines):
    """['1800 N Blanchard St', 'Findlay, OH 45840'] -> street, city, state, zip."""
    result = {"street": "", "city": "", "state": "", "zip": ""}
    if not address_lines:
        return result
    match = CITY_STATE_ZIP.match(address_lines[-1])
    if match:
        result["city"] = match["city"].strip()
        result["state"] = match["state"].upper()
        result["zip"] = match["zip"]
        result["street"] = ", ".join(address_lines[:-1])
    else:  # unexpected format: keep everything in street so nothing is lost
        result["street"] = ", ".join(address_lines)
    return result


def parse_detail(html, url):
    """Pull one community's fields from its detail page (a <dl> of label/value pairs)."""
    soup = BeautifulSoup(html, "html.parser")
    heading = soup.select_one("h1")
    fields = {}
    for term in soup.select("dl.detail dt"):
        value = term.find_next_sibling("dd")
        if value is not None:
            fields[term.get_text(strip=True).lower()] = value

    address = fields.get("address")
    address_lines = list(address.stripped_strings) if address else []
    care = fields.get("care offerings")
    care_offerings = [b.get_text(strip=True) for b in care.select(".badge")] if care else []
    if care and not care_offerings:  # plain text instead of badges
        care_offerings = [t for t in care.stripped_strings]

    def text(label):
        node = fields.get(label)
        return node.get_text(strip=True) if node else ""

    row = {"name": heading.get_text(strip=True) if heading else "", "source_url": url}
    row.update(parse_address(address_lines))
    row.update({
        "care_offerings": care_offerings,
        "phone": text("phone"),
        "administrator": text("administrator"),
    })
    return row


def check_row(row, card):
    """Return a list of human-readable problems with this row (empty list = clean)."""
    problems = []
    for field in ("name", "street", "city", "state", "zip"):
        if not row[field]:
            problems.append(f"missing {field}")
    if not row["care_offerings"]:
        problems.append("missing care offerings")
    expected = f"{row['city']}, {row['state']}"
    if card["city_state"] and card["city_state"] != expected:
        problems.append(f"directory says '{card['city_state']}' but page says '{expected}'")
    if card["name"] and card["name"] != row["name"]:
        problems.append(f"directory name '{card['name']}' differs from page name '{row['name']}'")
    for badge in card["badges"]:
        if badge not in row["care_offerings"]:
            problems.append(f"directory care '{badge}' not on page")
    return problems


# --------------------------------------------------------------------------- crawl
def crawl_directory(session):
    """Follow 'Next' links until they run out. Returns every card, de-duplicated by URL."""
    cards, seen_pages, url = {}, set(), f"{BASE_URL}/communities"
    while url and url not in seen_pages and len(seen_pages) < MAX_DIRECTORY_PAGES:
        seen_pages.add(url)
        page_cards, url = parse_directory(fetch(session, url), url)
        for card in page_cards:
            cards.setdefault(card["url"], card)
        time.sleep(REQUEST_DELAY_SECONDS)
    return list(cards.values()), len(seen_pages)


def crawl_extra_pages(session, known_urls):
    """Read the home and About pages. Returns (cards for communities the directory missed,
    the community count the site claims, failures). Cards from here have no directory details."""
    extra, stated_count, failures = {}, None, []
    for path in EXTRA_PAGES:
        url = f"{BASE_URL}{path}"
        try:
            html = fetch(session, url)
        except RuntimeError as error:
            failures.append(str(error))
            continue
        soup = BeautifulSoup(html, "html.parser")
        claim = STATED_COUNT.search(soup.get_text(" ", strip=True))
        if claim and stated_count is None:
            stated_count = int(claim.group(1))
        for link in soup.find_all("a", href=True):
            href = urljoin(url, link["href"])
            if (href.startswith(BASE_URL) and COMMUNITY_LINK.match(href[len(BASE_URL):])
                    and href not in known_urls):
                extra.setdefault(href, {"name": "", "url": href, "city_state": "", "badges": []})
        time.sleep(REQUEST_DELAY_SECONDS)
    return list(extra.values()), stated_count, failures


def scrape():
    """Returns (rows, directory page count, problems, failures, notes)."""
    session = requests.Session()
    session.headers["User-Agent"] = "bellhaven-pipeline/0.1 (analyst take-home)"
    cards, page_count = crawl_directory(session)
    extra_cards, stated_count, failures = crawl_extra_pages(session, {c["url"] for c in cards})
    extra_urls = {c["url"] for c in extra_cards}
    cards += extra_cards
    rows, problems, not_in_directory = [], {}, []
    for index, card in enumerate(cards, start=1):
        try:
            row = parse_detail(fetch(session, card["url"]), card["url"])
        except RuntimeError as error:
            failures.append(str(error))
            continue
        rows.append(row)
        if card["url"] in extra_urls:
            not_in_directory.append(row["name"])
        found = check_row(row, card)
        if found:
            problems[row["name"] or card["url"]] = found
        print(f"  [{index}/{len(cards)}] {row['name']}")
        time.sleep(REQUEST_DELAY_SECONDS)
    rows.sort(key=lambda r: r["name"].lower())
    notes = {"stated_count": stated_count, "not_in_directory": sorted(not_in_directory)}
    return rows, page_count, problems, failures, notes


# --------------------------------------------------------------------------- output
def write_outputs(rows, page_count, notes=None, directory=None):
    notes = notes or {"stated_count": None, "not_in_directory": []}
    out_dir = Path(directory) if directory else OUT_DIR
    out_dir.mkdir(exist_ok=True)
    with open(out_dir / "website_locations.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({**row, "care_offerings": "; ".join(row["care_offerings"])})
    payload = {
        "source": BASE_URL,
        "scraped_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "directory_pages": page_count,
        "count": len(rows),
        "home_page_stated_count": notes["stated_count"],
        "not_in_directory": notes["not_in_directory"],
        "locations": [{field: row[field] for field in FIELDS} for row in rows],
    }
    with open(out_dir / "website_locations.json", "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False)


def main():
    print(f"Scraping {BASE_URL} ...")
    rows, page_count, problems, failures, notes = scrape()
    write_outputs(rows, page_count, notes)

    print(f"\nDirectory pages read: {page_count}")
    print(f"Communities scraped:  {len(rows)}")
    states = sorted({r["state"] for r in rows if r["state"]})
    print(f"States found:         {', '.join(states)}")
    if notes["stated_count"] is not None:
        verdict = "matches" if notes["stated_count"] == len(rows) else "DOES NOT MATCH"
        print(f"Home page says:       {notes['stated_count']} communities ({verdict} the {len(rows)} scraped)")
    if notes["not_in_directory"]:
        print("\nLinked from the home/About page but NOT listed in the directory:")
        for name in notes["not_in_directory"]:
            print(f"  - {name}")
    if problems:
        print("\nCheck these (data was still saved):")
        for name, found in problems.items():
            print(f"  - {name}: {'; '.join(found)}")
    if failures:
        print("\nPages that could not be fetched:")
        for failure in failures:
            print(f"  - {failure}")
    print(f"\nWrote {OUT_DIR / 'website_locations.csv'} and website_locations.json")
    # A non-zero exit lets a scheduler (cron / GitHub Actions) notice a bad run.
    return 1 if failures or not rows else 0


if __name__ == "__main__":
    sys.exit(main())
