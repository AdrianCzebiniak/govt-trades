#!/usr/bin/env python3
"""
trades.py — US Government STOCK Act Disclosure Scraper

Fetches periodic transaction reports (PTRs) from Senate, House of Representatives,
and executive branch for a given date range. Outputs JSON to stdout.
All warnings and progress messages go to stderr.

Usage:
    python trades.py --start-date 2024-01-01 --end-date 2024-03-31 --pretty
    python trades.py --start-date 2024-01-01 --end-date 2024-03-31 --sources senate,house
    python trades.py --start-date 2024-01-01 --end-date 2024-03-31 --date-field transaction_date
"""

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone

import pdfplumber
import requests

try:
    import tls_client as _tls_client

    class _TLSSession:
        """Thin wrapper around tls_client.Session with a requests-compatible API."""
        def __init__(self):
            self._s = _tls_client.Session(client_identifier="chrome_120", random_tls_extension_order=True)

        @property
        def headers(self):
            return self._s.headers

        @property
        def cookies(self):
            return self._s.cookies

        def _fix(self, kwargs):
            if "timeout" in kwargs:
                kwargs["timeout_seconds"] = int(kwargs.pop("timeout"))
            kwargs.setdefault("allow_redirects", True)
            return kwargs

        def get(self, url, **kw):
            r = self._s.get(url, **self._fix(kw))
            r.raise_for_status = lambda: self._raise(r)
            return r

        def post(self, url, **kw):
            r = self._s.post(url, **self._fix(kw))
            r.raise_for_status = lambda: self._raise(r)
            return r

        @staticmethod
        def _raise(r):
            if r.status_code >= 400:
                raise requests.HTTPError(f"HTTP {r.status_code}", response=r)

    _TLS_CLIENT_AVAILABLE = True
except ImportError:
    _TLS_CLIENT_AVAILABLE = False

HEADERS = {"User-Agent": "govt-trades-cli/1.0 (public research; not commercial)"}
BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;"
        "q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,"
        "application/signed-exchange;v=b3;q=0.7"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "sec-ch-ua": '"Chromium";v="148", "Google Chrome";v="148", "Not/A)Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"macOS"',
    "Upgrade-Insecure-Requests": "1",
}

# browse CLI binary — used to extract Cloudflare-cleared session cookies
BROWSE_BIN = os.path.expanduser("~/.claude/skills/gstack/browse/dist/browse")

# Senate primary: efdsearch.senate.gov (official electronic filing system)
SENATE_SEARCH_HOME = "https://efdsearch.senate.gov/search/home/"
SENATE_DATA_ENDPOINT = "https://efdsearch.senate.gov/search/report/data/"
SENATE_PTR_VIEW = "https://efdsearch.senate.gov/search/view/ptr/{uuid}/"

# Senate fallback: GitHub-hosted aggregate (covers 2012–2021 only)
SENATE_DAILY_URL = (
    "https://raw.githubusercontent.com/timothycarambat/senate-stock-watcher-data"
    "/master/data/transaction_report_for_{date_slug}.json"
)
SENATE_FLAT_URL = (
    "https://raw.githubusercontent.com/timothycarambat/senate-stock-watcher-data"
    "/master/aggregate/all_transactions.json"
)
HOUSE_INDEX_URL = (
    "https://disclosures-clerk.house.gov/public_disc/financial-pdfs/{year}FD.zip"
)
HOUSE_PTR_URL = (
    "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/{year}/{doc_id}.pdf"
)

# House PTR PDFs use 8-column tables: ID | Owner | Asset | Transaction Type |
#   Date | Notification Date | Amount | Cap. Gains
# The Ticker and Asset Type are embedded in the Asset cell, e.g. "Apple Inc. (AAPL) [ST]"
HOUSE_ASSET_TYPE_CODES: dict[str, str] = {
    "ST": "Stock",
    "OP": "Stock Option",
    "CB": "Corporate Bond",
    "MF": "Mutual Fund",
    "OT": "Other Securities",
    "DO": "Debt Obligation",
    "FU": "Futures",
    "IN": "Index Fund",
    "RE": "Real Estate",
    "PE": "Private Equity",
    "LP": "Limited Partnership",
    "HG": "Hedge Fund",
    "SW": "Swap",
    "CU": "Cryptocurrency",
    "AR": "American Depositary Receipt",
    "WA": "Warrant",
    "GS": "Government Security",
    "CS": "Common Stock",
    "PS": "Preferred Stock",
    "TA": "Tax-Advantaged",
    "BA": "Bank Account",
}
HOUSE_OWNER_MAP: dict[str, str] = {
    "SP": "Spouse",
    "JT": "Joint",
    "DC": "Dependent Child",
    "SE": "Self",
    "": "Self",
}
HOUSE_TX_MAP: dict[str, str] = {
    "s": "sale",
    "p": "purchase",
    "e": "exchange",
    "s (partial)": "sale",
    "s (full)": "sale",
    "sale (full)": "sale",
    "sale (partial)": "sale",
    "purchase": "purchase",
    "exchange": "exchange",
}

# Maps raw asset type strings (lowercased) to canonical types.
# All types are included — no exclusions.
ASSET_TYPE_MAP: dict[str, str] = {
    "stock": "stock",
    "common stock": "stock",
    "preferred stock": "stock",
    "american depositary receipt": "stock",
    "adr": "stock",
    "depositary receipt": "stock",
    "equity": "stock",
    "stock option": "option",
    "option": "option",
    "call option": "option",
    "put option": "option",
    "options": "option",
    "corporate bond": "bond",
    "bond": "bond",
    "bonds": "bond",
    "government bond": "bond",
    "government security": "bond",
    "government securities": "bond",
    "municipal bond": "bond",
    "treasury": "bond",
    "u.s. treasury": "bond",
    "agency bond": "bond",
    "note": "bond",
    "t-bond": "bond",
    "t-note": "bond",
    "exchange traded fund": "etf",
    "etf": "etf",
    "exchange-traded fund": "etf",
    "closed end fund": "etf",
    "closed-end fund": "etf",
    "reit": "reit",
    "real estate investment trust": "reit",
    "publicly traded reit": "reit",
    "futures": "futures",
    "commodity future": "futures",
    "commodity futures": "futures",
    "future": "futures",
    "warrant": "warrant",
    "warrants": "warrant",
    "mutual fund": "mutual_fund",
    "money market fund": "mutual_fund",
    "index fund": "mutual_fund",
    "529 plan": "mutual_fund",
    "529": "mutual_fund",
    "real estate": "real_estate",
    "real property": "real_estate",
    "land": "real_estate",
    "property": "real_estate",
    "cryptocurrency": "crypto",
    "crypto": "crypto",
    "bitcoin": "crypto",
    "digital asset": "crypto",
    "virtual currency": "crypto",
    "private equity": "private_equity",
    "private fund": "private_equity",
    "hedge fund": "private_equity",
    "limited partnership": "private_equity",
    "venture capital": "private_equity",
    "other": "other",
    "other securities": "other",
}

TRANSACTION_TYPE_MAP: dict[str, str] = {
    "purchase": "purchase",
    "sale (full)": "sale",
    "sale (partial)": "sale",
    "sale_full": "sale",
    "sale_partial": "sale",
    "exchange": "exchange",
    "sold": "sale",
    "bought": "purchase",
    "buy": "purchase",
    "sell": "sale",
    "received": "other",
    "transfer": "other",
    "gift": "other",
}


# ---------------------------------------------------------------------------
# Pure normalizer functions (no I/O; fully testable)
# ---------------------------------------------------------------------------

def normalize_asset_type(raw: str) -> str:
    key = (raw or "").strip().lower()
    if key in ASSET_TYPE_MAP:
        return ASSET_TYPE_MAP[key]
    for known_key, canonical in ASSET_TYPE_MAP.items():
        if known_key in key:
            return canonical
    return "other"


def normalize_transaction_type(raw: str) -> str:
    key = (raw or "").strip().lower()
    return TRANSACTION_TYPE_MAP.get(key, "other")


def normalize_date(raw: str) -> str | None:
    if not raw or not raw.strip():
        return None
    raw = raw.strip()
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    # Handle M/D/YYYY where month/day have no leading zero
    parts = raw.split("/")
    if len(parts) == 3:
        try:
            m, d, y = int(parts[0]), int(parts[1]), int(parts[2])
            return date(y, m, d).isoformat()
        except (ValueError, TypeError):
            pass
    return None


def make_trade_id(trade: dict) -> str:
    ticker = (trade["asset"].get("ticker") or "").upper().strip()
    # Normalize amount formatting for dedup (e.g. "$1,001-$15,000" == "$1,001 - $15,000")
    amount = re.sub(r"\s*[-–]\s*", "-", (trade["transaction"].get("amount_range") or "").strip())
    canonical = json.dumps([
        trade["source"],
        (trade["filer"].get("name") or "").lower().strip(),
        ticker,
        trade["transaction"].get("transaction_date") or "",
        trade["transaction"].get("type") or "",
        amount,
    ])
    return "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()


def deduplicate(trades: list[dict]) -> list[dict]:
    seen: set[str] = set()
    result = []
    for trade in trades:
        tid = make_trade_id(trade)
        if tid not in seen:
            seen.add(tid)
            trade["id"] = tid
            result.append(trade)
    return result


# ---------------------------------------------------------------------------
# HTTP utility
# ---------------------------------------------------------------------------

def fetch_with_retry(url: str, timeout: int = 60, retries: int = 2) -> requests.Response:
    for attempt in range(retries):
        try:
            resp = requests.get(url, timeout=timeout, headers=HEADERS)
            resp.raise_for_status()
            return resp
        except (requests.Timeout, requests.ConnectionError) as e:
            if attempt == retries - 1:
                raise
            print(f"WARNING: Retry {attempt + 1} for {url}: {e}", file=sys.stderr)
            time.sleep(5)
    raise RuntimeError("unreachable")


# ---------------------------------------------------------------------------
# Senate pipeline — primary: efdsearch.senate.gov; fallback: GitHub (pre-2022)
# ---------------------------------------------------------------------------

def _parse_senate_state(office: str) -> str:
    if "[" in office and "]" in office:
        return office[office.rfind("[") + 1 : office.rfind("]")]
    if "(" in office and ")" in office:
        inner = office[office.rfind("(") + 1 : office.rfind(")")]
        for part in inner.split(","):
            part = part.strip()
            if len(part) == 2 and part.isalpha():
                return part.upper()
    return "unknown"


def _strip_html(s: str) -> str:
    return re.sub(r"<[^>]+>", "", s or "").strip()


def normalize_senate_record(record: dict, txn: dict) -> dict:
    """Normalize a GitHub daily-file record (nested format with date_recieved)."""
    filer_name = f"{record.get('first_name', '')} {record.get('last_name', '')}".strip()
    office = record.get("office", "")
    # Tickers in the GitHub data sometimes contain HTML anchor tags; strip them
    ticker = _strip_html(txn.get("ticker") or "").strip() or None
    asset_type_raw = txn.get("asset_type", "")
    return {
        "source": "senate",
        "filer": {
            "name": filer_name,
            "title": "Senator",
            "party": "unknown",
            "state": _parse_senate_state(office),
            "office": office,
        },
        "asset": {
            "ticker": ticker,
            "name": (txn.get("asset_description") or "").strip() or None,
            "type": normalize_asset_type(asset_type_raw),
            "type_raw": asset_type_raw,
        },
        "transaction": {
            "type": normalize_transaction_type(txn.get("type", "")),
            "transaction_date": normalize_date(txn.get("transaction_date", "")),
            # Source data has a typo: "date_recieved" not "date_received"
            "disclosure_date": normalize_date(record.get("date_recieved", "")),
            "amount_range": (txn.get("amount") or "").strip() or None,
            "owner": (txn.get("owner") or "").strip() or None,
            "comment": (txn.get("comment") or "").strip() or None,
        },
        "filing_url": record.get("ptr_link") or None,
    }


def normalize_senate_flat(txn: dict) -> dict:
    """Normalize a flat-aggregate record (has senator field, no disclosure_date)."""
    ticker = _strip_html(txn.get("ticker") or "").strip() or None
    asset_type_raw = txn.get("asset_type", "")
    return {
        "source": "senate",
        "filer": {
            "name": (txn.get("senator") or "").strip(),
            "title": "Senator",
            "party": "unknown",
            "state": "unknown",
            "office": "",
        },
        "asset": {
            "ticker": ticker,
            "name": (txn.get("asset_description") or "").strip() or None,
            "type": normalize_asset_type(asset_type_raw),
            "type_raw": asset_type_raw,
        },
        "transaction": {
            "type": normalize_transaction_type(txn.get("type", "")),
            "transaction_date": normalize_date(txn.get("transaction_date", "")),
            "disclosure_date": None,
            "amount_range": (txn.get("amount") or "").strip() or None,
            "owner": (txn.get("owner") or "").strip() or None,
            "comment": (txn.get("comment") or "").strip() or None,
        },
        "filing_url": txn.get("ptr_link") or None,
    }


def normalize_senate_html(txn_row: dict, ptr_meta: dict) -> dict:
    """Normalize a row parsed from an efdsearch PTR HTML page."""
    ticker = (txn_row.get("ticker") or "").strip() or None
    asset_type_raw = txn_row.get("asset_type", "")
    return {
        "source": "senate",
        "filer": {
            "name": ptr_meta.get("filer_name", ""),
            "title": "Senator",
            "party": "unknown",
            "state": ptr_meta.get("state", "unknown"),
            "office": ptr_meta.get("office", ""),
        },
        "asset": {
            "ticker": ticker,
            "name": (txn_row.get("asset_name") or "").strip() or None,
            "type": normalize_asset_type(asset_type_raw),
            "type_raw": asset_type_raw,
        },
        "transaction": {
            "type": normalize_transaction_type(txn_row.get("type", "")),
            "transaction_date": normalize_date(txn_row.get("transaction_date", "")),
            "disclosure_date": ptr_meta.get("disclosure_date"),
            "amount_range": (txn_row.get("amount") or "").strip() or None,
            "owner": (txn_row.get("owner") or "").strip() or None,
            "comment": (txn_row.get("comment") or "").strip() or None,
        },
        "filing_url": SENATE_PTR_VIEW.format(uuid=ptr_meta["uuid"]),
    }


def _browse_senate_cookies() -> dict | None:
    """Extract efdsearch.senate.gov cookies from the browse browser session.

    The Senate site uses a Cloudflare JS challenge that Python HTTP clients
    can't pass. browse (headless Chromium) has already cleared the challenge,
    so we borrow its cookies and inject them into the requests session.
    """
    browse = BROWSE_BIN if os.path.isfile(BROWSE_BIN) else shutil.which("browse")
    if not browse:
        return None
    try:
        # Navigate — starts the browse daemon if not running (~3s first time)
        r = subprocess.run([browse, "goto", SENATE_SEARCH_HOME],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return None

        # If we landed on the home page the agreement hasn't been accepted yet
        url_r = subprocess.run([browse, "url"], capture_output=True, text=True, timeout=10)
        if "home" in url_r.stdout:
            subprocess.run(
                [browse, "js", "document.getElementById('agree_statement').click()"],
                capture_output=True, timeout=15,
            )
            time.sleep(2)  # Wait for redirect + cookie set

        # Export cookies; strip UNTRUSTED wrapper if present
        c_r = subprocess.run([browse, "cookies"], capture_output=True, text=True, timeout=15)
        raw = c_r.stdout.strip()
        if "BEGIN UNTRUSTED" in raw:
            m = re.search(r"\[.*\]", raw, re.DOTALL)
            raw = m.group(0) if m else "[]"
        cookie_list = json.loads(raw)
        return {c["name"]: c["value"] for c in cookie_list
                if "senate.gov" in c.get("domain", "")}
    except Exception as e:
        print(f"WARNING: browse cookie extraction failed: {e}", file=sys.stderr)
        return None


def _senate_setup_session():
    """Establish an efdsearch.senate.gov session that has accepted the prohibition agreement."""
    # Try browse-injected cookies first; Cloudflare is already cleared, so plain
    # requests.Session() works and avoids tls_client's missing raise_for_status.
    browse_cookies = _browse_senate_cookies()
    if browse_cookies:
        print("INFO: Using browse session cookies for Senate eFD.", file=sys.stderr)
        sess = requests.Session()
        sess.headers.update(BROWSER_HEADERS)
        for name, value in browse_cookies.items():
            sess.cookies.set(name, value, domain="efdsearch.senate.gov", path="/")
    elif _TLS_CLIENT_AVAILABLE:
        sess = _TLSSession()
        sess.headers.update(BROWSER_HEADERS)
    else:
        sess = requests.Session()
        sess.headers.update(BROWSER_HEADERS)

    # GET home page — picks up csrftoken cookie and the form's csrfmiddlewaretoken
    r1 = sess.get(SENATE_SEARCH_HOME, timeout=20, headers={
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
    })
    r1.raise_for_status()

    # The form token is NOT the same as the csrftoken cookie — parse it from the HTML
    m = re.search(r'name="csrfmiddlewaretoken"\s+value="([^"]+)"', r1.text)
    if not m:
        m = re.search(r'csrfmiddlewaretoken[^>]+value="([^"]+)"', r1.text)
    form_csrf = m.group(1) if m else sess.cookies.get("csrftoken", "")

    # POST the agreement — mirrors exactly what the browser sends
    sess.post(
        SENATE_SEARCH_HOME,
        data={"prohibition_agreement": "1", "csrfmiddlewaretoken": form_csrf},
        timeout=20,
        allow_redirects=True,
        headers={
            "Origin": "https://efdsearch.senate.gov",
            "Referer": SENATE_SEARCH_HOME,
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-User": "?1",
        },
    )
    time.sleep(1)
    return sess


def _senate_search_ptrs(sess: requests.Session, start: date, end: date) -> list[dict]:
    """Query the DataTables endpoint for PTR filings in the date range.

    Returns a list of dicts with: uuid, filer_name, state, office, disclosure_date.
    Paginates automatically until all records are retrieved.

    Row format (5 cols): first_name | last_name | name+title | link_html | date
    report_types/filer_types must be integer arrays without quotes; string arrays cause 503.
    Dates must include time component: MM/DD/YYYY HH:MM:SS.
    """
    # Server requires time component on dates; bare MM/DD/YYYY triggers a 503
    start_str = start.strftime("%m/%d/%Y 00:00:00")
    end_str = end.strftime("%m/%d/%Y 23:59:59")
    csrf = sess.cookies.get("csrftoken", "")
    ptrs = []
    offset = 0
    page_size = 100

    while True:
        resp = sess.post(
            SENATE_DATA_ENDPOINT,
            data={
                "draw": str(offset // page_size + 1),
                "start": str(offset),
                "length": str(page_size),
                "report_types": "[11]",   # integers (not strings) — server rejects ["11"]
                "filer_types": "[1]",     # 1 = Senator; integers required
                "submitted_start_date": start_str,
                "submitted_end_date": end_str,
                "candidate_state": "",
                "senator_state": "",
                "office_id": "",
                "first_name": "",
                "last_name": "",
            },
            timeout=30,
            headers={
                "Referer": "https://efdsearch.senate.gov/search/",
                "X-CSRFToken": csrf,
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "Origin": "https://efdsearch.senate.gov",
                "Sec-Fetch-Dest": "empty",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        resp.raise_for_status()
        data = resp.json()

        for row in data.get("data", []):
            # Columns: [first_name, last_name, name_and_title, link_html, date_str]
            if len(row) < 5:
                continue
            link_html = row[3]
            uuid_match = re.search(r"/search/view/ptr/([^/\"']+)/", link_html)
            if not uuid_match:
                continue
            uuid = uuid_match.group(1)
            # Name from col[2]: "Last, First (Senator)" or "Last, First"
            name_title = re.sub(r"<[^>]+>", "", row[2]).strip()
            # Extract state from title text if present, otherwise leave empty
            state_match = re.search(r"\((?:Senator|Representative),?\s*([A-Z]{2})\)", name_title)
            state = state_match.group(1) if state_match else ""
            filer_name = re.sub(r"\s*\(.*?\)\s*$", "", name_title).strip()
            disc_date = normalize_date(row[4].strip())
            ptrs.append({
                "uuid": uuid,
                "filer_name": filer_name,
                "state": state,
                "office": f"U.S. Senator{', ' + state if state else ''}",
                "disclosure_date": disc_date,
            })

        total = int(data.get("recordsFiltered", 0))
        offset += page_size
        if offset >= total:
            break
        time.sleep(0.3)

    return ptrs


def _senate_parse_ptr_html(html: str, ptr_meta: dict) -> list[dict]:
    """Parse transactions from an efdsearch PTR detail page."""
    table_match = re.search(r"<table[^>]*>(.*?)</table>", html, re.DOTALL | re.IGNORECASE)
    if not table_match:
        return []

    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", table_match.group(1), re.DOTALL)
    results = []
    for row in rows[1:]:  # skip header row
        cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.DOTALL)
        clean = [re.sub(r"<[^>]+>", " ", c).strip() for c in cells]
        if len(clean) < 8 or not any(clean):
            continue
        # Columns: # | Transaction Date | Owner | Ticker | Asset Name | Asset Type | Type | Amount | Comment
        results.append({
            "transaction_date": clean[1] if len(clean) > 1 else "",
            "owner": clean[2] if len(clean) > 2 else "",
            "ticker": clean[3] if len(clean) > 3 else "",
            "asset_name": clean[4] if len(clean) > 4 else "",
            "asset_type": clean[5] if len(clean) > 5 else "",
            "type": clean[6] if len(clean) > 6 else "",
            "amount": clean[7] if len(clean) > 7 else "",
            "comment": clean[8] if len(clean) > 8 else "",
        })
    return results


def _fetch_senate_via_efdsearch(
    start: date, end: date, date_field: str
) -> list[dict]:
    """Primary Senate source: scrape efdsearch.senate.gov."""
    sess = _senate_setup_session()
    ptrs = _senate_search_ptrs(sess, start, end)
    print(f"INFO: Senate eFD: {len(ptrs)} PTR filings found.", file=sys.stderr)

    trades = []
    for ptr_meta in ptrs:
        time.sleep(0.5)
        url = SENATE_PTR_VIEW.format(uuid=ptr_meta["uuid"])
        try:
            r = sess.get(url, timeout=20)
            r.raise_for_status()
        except Exception as e:
            print(f"WARNING: Could not fetch Senate PTR {ptr_meta['uuid']}: {e}", file=sys.stderr)
            continue

        for row in _senate_parse_ptr_html(r.text, ptr_meta):
            trade = normalize_senate_html(row, ptr_meta)
            # Apply transaction_date filter if needed
            if date_field == "transaction_date":
                td_str = trade["transaction"].get("transaction_date")
                if not td_str or not (start <= date.fromisoformat(td_str) <= end):
                    continue
            trades.append(trade)

    return trades


def _fetch_senate_github_fallback(
    start: date, end: date, date_field: str
) -> list[dict]:
    """Fallback Senate source: GitHub aggregate (covers 2012–2021 only)."""
    trades: list[dict] = []

    if date_field == "disclosure_date":
        # Daily files are named by disclosure date
        current = start
        while current <= end:
            date_slug = current.strftime("%m_%d_%Y")
            url = SENATE_DAILY_URL.format(date_slug=date_slug)
            try:
                resp = requests.get(url, timeout=15, headers=HEADERS)
                if resp.status_code == 404:
                    current += timedelta(days=1)
                    continue
                resp.raise_for_status()
                for record in resp.json():
                    for txn in record.get("transactions", []):
                        trades.append(normalize_senate_record(record, txn))
            except requests.HTTPError:
                pass
            except Exception as e:
                print(f"WARNING: Senate GitHub {date_slug}: {e}", file=sys.stderr)
            current += timedelta(days=1)
    else:
        # transaction_date mode: use flat aggregate for pre-2021 data
        try:
            resp = fetch_with_retry(SENATE_FLAT_URL)
            for txn in resp.json():
                td_str = normalize_date(txn.get("transaction_date", ""))
                if td_str and start <= date.fromisoformat(td_str) <= end:
                    trades.append(normalize_senate_flat(txn))
        except Exception as e:
            print(f"WARNING: Senate flat aggregate failed: {e}", file=sys.stderr)

    return trades


def fetch_senate(start: date, end: date, date_field: str) -> list[dict]:
    print("INFO: Fetching Senate disclosures...", file=sys.stderr)

    # Try official efdsearch.senate.gov first (current data)
    try:
        trades = _fetch_senate_via_efdsearch(start, end, date_field)
        print(f"INFO: Senate: {len(trades)} trades in range.", file=sys.stderr)
        return trades
    except Exception as e:
        print(
            f"WARNING: Senate eFD scraper failed ({e}). "
            "Falling back to GitHub archive (covers 2012–2021 only).",
            file=sys.stderr,
        )

    # Fallback: GitHub community data
    trades = _fetch_senate_github_fallback(start, end, date_field)
    print(f"INFO: Senate (GitHub fallback): {len(trades)} trades in range.", file=sys.stderr)
    return trades


# ---------------------------------------------------------------------------
# House pipeline
# ---------------------------------------------------------------------------

def _fetch_house_ptr_pdf(doc_id: str, year: int) -> bytes:
    url = HOUSE_PTR_URL.format(year=year, doc_id=doc_id)
    return fetch_with_retry(url, timeout=30).content


def _clean_cell(c: str | None) -> str:
    """Strip null bytes, newlines, and extra whitespace from a PDF cell value."""
    if c is None:
        return ""
    return re.sub(r"[\x00-\x08\x0b-\x1f]+", " ", c).replace("\n", " ").strip()


def _extract_house_asset_fields(asset_raw: str) -> tuple[str | None, str, str]:
    """Parse 'Apple Inc. (AAPL) [ST]' → (ticker, asset_name, type_code)."""
    asset_raw = _clean_cell(asset_raw)
    ticker_m = re.search(r"\(([A-Z0-9.:/ -]{1,12})\)", asset_raw)
    ticker = ticker_m.group(1).strip() if ticker_m else None
    type_m = re.search(r"\[([A-Z]{1,4})\]", asset_raw)
    type_code = type_m.group(1) if type_m else ""
    name = re.sub(r"\([^)]+\)", "", asset_raw)
    name = re.sub(r"\[[^\]]+\]", "", name).strip().strip(",").strip()
    return ticker, name, type_code


def _parse_merged_house_row(text: str) -> dict | None:
    """Parse a House PTR row where pdfplumber merged all columns into the first cell."""
    text = re.sub(r"[\x00-\x08\x0b-\x1f]+", " ", text)
    text = re.sub(r"\bF\s+S\b.*", "", text)  # strip "Fund Status: New" tail
    text = text.replace("\n", " ").strip()

    dates = re.findall(r"\d{1,2}/\d{1,2}/\d{4}", text)
    if len(dates) < 2:
        return None
    tx_date, notif_date = dates[0], dates[1]

    before_dates = text[: text.index(tx_date)].strip()
    # Transaction type is the last token(s) before the first date
    tx_m = re.search(r"\b(S\s*\(partial\)|S\s*\(Full\)|S|P|E)\s*$", before_dates, re.IGNORECASE)
    if not tx_m:
        return None
    tx_type = tx_m.group(1).strip()
    asset_and_owner = before_dates[: tx_m.start()].strip()

    # Extract ticker + type code from the asset block
    ticker, asset_name, type_code = _extract_house_asset_fields(asset_and_owner)

    # Owner code is the first word if it's ≤3 uppercase letters
    owner_m = re.match(r"^([A-Z]{1,3})\s+", asset_and_owner)
    if owner_m:
        owner = owner_m.group(1)
        # Remove owner prefix from asset_name if it crept in
        asset_name = re.sub(r"^" + re.escape(owner) + r"\s+", "", asset_name).strip()
    else:
        owner = ""

    after_second = text[text.index(notif_date) + len(notif_date) :].strip()
    # Strip embedded type-code annotations like "[ST]" that can split the amount range
    after_second_clean = re.sub(r"\[[A-Z]{1,4}\]", "", after_second)
    amount_m = re.search(
        r"(?:Over\s+)?\$[\d,]+\s*[-–]\s*\$[\d,]+|Over\s+\$[\d,]+",
        after_second_clean,
    )
    amount = amount_m.group(0).strip() if amount_m else ""

    return {
        "owner": owner,
        "asset_name": asset_name,
        "ticker": ticker,
        "type_code": type_code,
        "transaction_type": tx_type,
        "transaction_date": tx_date,
        "notification_date": notif_date,
        "amount": amount,
    }


def parse_house_pdf(pdf_bytes: bytes, meta: dict) -> list[dict]:
    rows: list[dict] = []
    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for page in pdf.pages:
                tables = page.extract_tables()
                for table in tables:
                    if not table or len(table) < 2:
                        continue
                    for ri, row in enumerate(table):
                        if ri == 0:
                            continue  # skip header
                        if not row:
                            continue

                        cells = [_clean_cell(c) for c in row]

                        if all(c == "" for c in cells[1:]):
                            # All data is in cells[0] — could be merged row or annotation-only
                            if not cells[0]:
                                continue
                            # Skip if it's ONLY a fund-status annotation with no transaction data
                            # (i.e., after stripping the annotation there's nothing left)
                            stripped = re.sub(r"\bF\s+S\b.*", "", cells[0]).strip()
                            if not stripped:
                                continue
                            parsed = _parse_merged_house_row(cells[0])
                            if parsed:
                                rows.append(parsed)
                        else:
                            # Properly separated row
                            # Skip if it looks like an annotation ("F S: New")
                            asset_cell = cells[2] if len(cells) > 2 else ""
                            if not asset_cell or re.search(r"\bF\s+S\b", asset_cell):
                                continue
                            if not any(cells[2:]):
                                continue
                            ticker, asset_name, type_code = _extract_house_asset_fields(asset_cell)
                            rows.append({
                                "owner": cells[1] if len(cells) > 1 else "",
                                "asset_name": asset_name,
                                "ticker": ticker,
                                "type_code": type_code,
                                "transaction_type": cells[3] if len(cells) > 3 else "",
                                "transaction_date": cells[4] if len(cells) > 4 else "",
                                "notification_date": cells[5] if len(cells) > 5 else "",
                                "amount": cells[6] if len(cells) > 6 else "",
                            })
    except Exception as e:
        print(
            f"WARNING: pdfplumber failed on DocID {meta.get('doc_id', '?')}: {e}",
            file=sys.stderr,
        )
    return rows


def normalize_house_record(row: dict, meta: dict) -> dict | None:
    ticker = (row.get("ticker") or "").strip() or None
    asset_name = (row.get("asset_name") or "").strip()
    if not ticker and not asset_name:
        return None

    type_code = row.get("type_code", "")
    asset_type_raw = HOUSE_ASSET_TYPE_CODES.get(type_code, type_code or "")
    tx_type_raw = (row.get("transaction_type") or "").strip()
    canonical_tx = HOUSE_TX_MAP.get(tx_type_raw.lower(), normalize_transaction_type(tx_type_raw))
    owner_raw = (row.get("owner") or "").strip()
    owner_display = HOUSE_OWNER_MAP.get(owner_raw, owner_raw or "Self")

    state_dst = meta.get("state_dst", "")
    state = state_dst[:2] if len(state_dst) >= 2 else "unknown"

    return {
        "source": "house",
        "filer": {
            "name": f"{meta.get('first', '')} {meta.get('last', '')}".strip(),
            "title": "Representative",
            "party": "unknown",
            "state": state,
            "office": f"U.S. Representative, {state_dst}",
        },
        "asset": {
            "ticker": ticker,
            "name": asset_name or None,
            "type": normalize_asset_type(asset_type_raw),
            "type_raw": asset_type_raw or "Unknown",
        },
        "transaction": {
            "type": canonical_tx,
            "transaction_date": normalize_date(row.get("transaction_date", "")),
            "disclosure_date": meta.get("filing_date"),
            "amount_range": re.sub(r"\s*[-–]\s*", " - ", (row.get("amount") or "").strip()) or None,
            "owner": owner_display,
            "comment": None,
        },
        "filing_url": HOUSE_PTR_URL.format(year=meta["year"], doc_id=meta["doc_id"]),
    }


def fetch_house(start: date, end: date, date_field: str) -> list[dict]:
    years = list(range(start.year, end.year + 1))
    print(f"INFO: Fetching House disclosures for {years}...", file=sys.stderr)
    all_trades: list[dict] = []

    for year in years:
        url = HOUSE_INDEX_URL.format(year=year)
        try:
            resp = fetch_with_retry(url, timeout=120)
        except requests.HTTPError as e:
            code = e.response.status_code if e.response is not None else "?"
            print(
                f"WARNING: House index {year} returned HTTP {code} — skipping year.",
                file=sys.stderr,
            )
            continue
        except Exception as e:
            print(f"WARNING: Could not fetch House index {year}: {e}", file=sys.stderr)
            continue

        try:
            with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                with zf.open(f"{year}FD.xml") as f:
                    tree = ET.parse(f)
        except Exception as e:
            print(f"WARNING: Could not parse House index ZIP {year}: {e}", file=sys.stderr)
            continue

        ptrs = []
        root = tree.getroot()
        for member in root.findall(".//Member"):
            if (member.findtext("FilingType") or "").strip() != "P":
                continue
            filing_date = normalize_date((member.findtext("FilingDate") or "").strip())
            if not filing_date:
                continue
            if date_field == "disclosure_date":
                fd = date.fromisoformat(filing_date)
                if not (start <= fd <= end):
                    continue
            ptrs.append({
                "doc_id": (member.findtext("DocID") or "").strip(),
                "first": (member.findtext("First") or "").strip(),
                "last": (member.findtext("Last") or "").strip(),
                "state_dst": (member.findtext("StateDst") or "").strip(),
                "filing_date": filing_date,
                "year": year,
            })

        print(f"INFO: House {year}: {len(ptrs)} PTRs to fetch.", file=sys.stderr)

        for ptr in ptrs:
            if not ptr["doc_id"]:
                continue
            time.sleep(0.5)  # avoid hammering the server
            try:
                pdf_bytes = _fetch_house_ptr_pdf(ptr["doc_id"], ptr["year"])
            except Exception as e:
                print(f"WARNING: Could not fetch House PDF {ptr['doc_id']}: {e}", file=sys.stderr)
                continue

            for row in parse_house_pdf(pdf_bytes, ptr):
                trade = normalize_house_record(row, ptr)
                if trade is None:
                    continue
                if date_field == "transaction_date":
                    td_str = trade["transaction"].get("transaction_date")
                    if not td_str:
                        continue
                    if not (start <= date.fromisoformat(td_str) <= end):
                        continue
                all_trades.append(trade)

    print(f"INFO: House: {len(all_trades)} trades in range.", file=sys.stderr)
    return all_trades


# ---------------------------------------------------------------------------
# Executive branch stub
# ---------------------------------------------------------------------------

def fetch_executive(start: date, end: date, date_field: str) -> list[dict]:  # noqa: ARG001
    print(
        "WARNING: Executive branch source not available (no free public API). Skipping.",
        file=sys.stderr,
    )
    return []


# ---------------------------------------------------------------------------
# Output assembly
# ---------------------------------------------------------------------------

def build_output(
    trades: list[dict],
    args: argparse.Namespace,
    source_statuses: dict[str, bool],
    source_errors: dict[str, str],
) -> dict:
    deduped = deduplicate(trades)
    return {
        "meta": {
            "start_date": args.start_date.isoformat(),
            "end_date": args.end_date.isoformat(),
            "date_field": args.date_field,
            "sources_queried": args.sources,
            "sources_available": source_statuses,
            "source_errors": source_errors,
            "total_trades": len(deduped),
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        },
        "trades": deduped,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Scrape US government STOCK Act trade disclosures and output JSON.\n"
            "JSON → stdout. Progress/warnings → stderr."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--start-date", required=True,
        type=lambda s: date.fromisoformat(s),
        metavar="YYYY-MM-DD",
        help="Start date (inclusive)",
    )
    parser.add_argument(
        "--end-date", required=True,
        type=lambda s: date.fromisoformat(s),
        metavar="YYYY-MM-DD",
        help="End date (inclusive)",
    )
    parser.add_argument(
        "--sources", default="senate,house,executive",
        type=lambda s: [x.strip().lower() for x in s.split(",")],
        metavar="LIST",
        help="Comma-separated sources: senate,house,executive (default: all)",
    )
    parser.add_argument(
        "--date-field", default="disclosure_date",
        choices=["disclosure_date", "transaction_date"],
        dest="date_field",
        help="Which date to filter on (default: disclosure_date)",
    )
    parser.add_argument(
        "--pretty", action="store_true",
        help="Pretty-print JSON output",
    )

    args = parser.parse_args()

    if args.start_date > args.end_date:
        parser.error("--start-date must be on or before --end-date")

    valid_sources = {"senate", "house", "executive"}
    for s in args.sources:
        if s not in valid_sources:
            parser.error(f"Unknown source '{s}'. Valid: {', '.join(sorted(valid_sources))}")

    return args


def main() -> None:
    args = parse_args()

    pipelines = {
        "senate": lambda: fetch_senate(args.start_date, args.end_date, args.date_field),
        "house": lambda: fetch_house(args.start_date, args.end_date, args.date_field),
        "executive": lambda: fetch_executive(args.start_date, args.end_date, args.date_field),
    }

    source_statuses: dict[str, bool] = {}
    source_errors: dict[str, str] = {}
    all_trades: list[dict] = []

    for source_name in args.sources:
        try:
            trades = pipelines[source_name]()
            all_trades.extend(trades)
            source_statuses[source_name] = True
        except Exception as e:
            print(f"ERROR: {source_name} source failed: {e}", file=sys.stderr)
            source_statuses[source_name] = False
            source_errors[source_name] = str(e)

    output = build_output(all_trades, args, source_statuses, source_errors)
    indent = 2 if args.pretty else None
    print(json.dumps(output, indent=indent, default=str))


if __name__ == "__main__":
    main()
