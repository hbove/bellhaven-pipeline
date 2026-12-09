"""Small client for the Bellhaven CRM sandbox API.

- Reads the token from the BELLHAVEN_TOKEN environment variable (never from a file in the repo).
- Sends `Authorization: Bearer <token>` on EVERY request.
- Retries network errors, 429 and 5xx with a short wait; fails loudly on other errors.
- Pages through list endpoints with page / page_size until a page adds nothing new.
- Appends one line per call (method, path, status) to data/api_calls.log. The token is never logged.

This step only reads. Write methods (PATCH / POST) come later, behind the approval step.
"""
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

BASE_URL = os.environ.get(
    "BELLHAVEN_API_URL", "https://analyst-assessment-production.up.railway.app/api/v1"
).rstrip("/")
LOG_FILE = Path(__file__).resolve().parent / "data" / "api_calls.log"
RETRY_STATUSES = {429, 500, 502, 503, 504}
LIST_KEYS = ("items", "results", "data", "accounts", "contacts")
ID_KEYS = ("id", "account_id", "contact_id")  # this API names the id after the record type


class ApiError(RuntimeError):
    """Raised when the API returns an error we should not retry."""


def extract_records(payload):
    """The docs don't show response shapes, so accept a bare list or a dict wrapping one."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in LIST_KEYS:
            if isinstance(payload.get(key), list):
                return payload[key]
        for value in payload.values():
            if isinstance(value, list):
                return value
    raise ApiError(f"could not find a list of records in the response: {str(payload)[:200]}")


class CRMClient:
    def __init__(self, token=None, base_url=None, log_file=LOG_FILE, retry_wait=1.0):
        token = token or os.environ.get("BELLHAVEN_TOKEN")
        if not token:
            raise SystemExit(
                "No API token found. In Terminal run:  export BELLHAVEN_TOKEN='your-token'\n"
                "(set it in the same Terminal window you run the script from)"
            )
        self.base_url = (base_url or BASE_URL).rstrip("/")
        self.log_file = log_file
        self.retry_wait = retry_wait
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "bellhaven-pipeline/0.1 (analyst take-home)",
        })

    def _log(self, method, path, outcome):
        if not self.log_file:
            return
        self.log_file.parent.mkdir(exist_ok=True)
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with open(self.log_file, "a", encoding="utf-8") as handle:
            handle.write(f"{stamp} {method} {path} {outcome}\n")

    def request(self, method, path, params=None, json_body=None, tries=4):
        url = f"{self.base_url}/{path.lstrip('/')}"
        if method.upper() == "POST":
            tries = 1  # never retry a create: if the first attempt got through, a retry makes a second account
        for attempt in range(1, tries + 1):
            try:
                response = self.session.request(
                    method, url, params=params, json=json_body, timeout=30)
            except requests.RequestException as error:
                self._log(method, path, f"network error: {error}")
                if attempt == tries:
                    raise ApiError(f"{method} {path} failed: {error}") from error
                time.sleep(self.retry_wait * attempt)
                continue
            self._log(method, path, response.status_code)
            if response.status_code in RETRY_STATUSES and attempt < tries:
                time.sleep(self.retry_wait * attempt)
                continue
            if response.status_code == 401:
                raise ApiError(f"{method} {path} -> 401: the token was rejected. Check BELLHAVEN_TOKEN.")
            if response.status_code >= 400:
                raise ApiError(f"{method} {path} -> {response.status_code}: {response.text[:300]}")
            return response.json() if response.content else None

    def get(self, path, params=None):
        return self.request("GET", path, params=params)

    def list_all(self, path, params=None, page_size=50, max_pages=200):
        """Return every record from a list endpoint, following pages until one adds nothing new."""
        records, seen_ids = [], set()
        for page in range(1, max_pages + 1):
            query = dict(params or {})
            query.update(page=page, page_size=page_size)
            batch = extract_records(self.get(path, query))
            fresh = []
            for record in batch:
                record_id = None
                if isinstance(record, dict):
                    record_id = next((record[k] for k in ID_KEYS if record.get(k)), None)
                if record_id is not None:
                    if record_id in seen_ids:
                        continue  # server ignored the page number, or repeated a row
                    seen_ids.add(record_id)
                fresh.append(record)
            records.extend(fresh)
            if not fresh:
                break
        return records
