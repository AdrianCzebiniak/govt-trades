"""Unit tests for pure normalizer and dedup functions. No network required."""

import pytest
from trades import (
    normalize_asset_type,
    normalize_date,
    normalize_transaction_type,
    normalize_senate_record,
    normalize_senate_flat,
    normalize_house_record,
    make_trade_id,
    deduplicate,
)


# --- normalize_date ---

def test_normalize_date_mmddyyyy():
    assert normalize_date("01/15/2024") == "2024-01-15"


def test_normalize_date_iso():
    assert normalize_date("2024-01-15") == "2024-01-15"


def test_normalize_date_no_leading_zeros():
    assert normalize_date("1/5/2024") == "2024-01-05"


def test_normalize_date_empty():
    assert normalize_date("") is None
    assert normalize_date("  ") is None
    assert normalize_date(None) is None


def test_normalize_date_garbage():
    assert normalize_date("N/A") is None
    assert normalize_date("unknown") is None


# --- normalize_asset_type ---

def test_asset_type_stock():
    assert normalize_asset_type("Stock") == "stock"
    assert normalize_asset_type("Common Stock") == "stock"
    assert normalize_asset_type("PREFERRED STOCK") == "stock"


def test_asset_type_option():
    assert normalize_asset_type("Stock Option") == "option"
    assert normalize_asset_type("option") == "option"


def test_asset_type_etf():
    assert normalize_asset_type("Exchange Traded Fund") == "etf"
    assert normalize_asset_type("ETF") == "etf"


def test_asset_type_bond():
    assert normalize_asset_type("Corporate Bond") == "bond"
    assert normalize_asset_type("U.S. Treasury") == "bond"


def test_asset_type_reit():
    assert normalize_asset_type("REIT") == "reit"
    assert normalize_asset_type("Real Estate Investment Trust") == "reit"


def test_asset_type_real_estate():
    assert normalize_asset_type("Real Estate") == "real_estate"
    assert normalize_asset_type("Real Property") == "real_estate"


def test_asset_type_mutual_fund():
    assert normalize_asset_type("Mutual Fund") == "mutual_fund"


def test_asset_type_crypto():
    assert normalize_asset_type("Cryptocurrency") == "crypto"
    assert normalize_asset_type("Digital Asset") == "crypto"


def test_asset_type_private_equity():
    assert normalize_asset_type("Hedge Fund") == "private_equity"
    assert normalize_asset_type("Private Equity") == "private_equity"


def test_asset_type_unknown_falls_back_to_other():
    assert normalize_asset_type("Widget Derivatives") == "other"
    assert normalize_asset_type("") == "other"


# --- normalize_transaction_type ---

def test_transaction_type_purchase():
    assert normalize_transaction_type("Purchase") == "purchase"
    assert normalize_transaction_type("Buy") == "purchase"


def test_transaction_type_sale():
    assert normalize_transaction_type("Sale (Full)") == "sale"
    assert normalize_transaction_type("Sale (Partial)") == "sale"
    assert normalize_transaction_type("sale_full") == "sale"
    assert normalize_transaction_type("sale_partial") == "sale"
    assert normalize_transaction_type("Sold") == "sale"


def test_transaction_type_exchange():
    assert normalize_transaction_type("Exchange") == "exchange"


def test_transaction_type_unknown():
    assert normalize_transaction_type("Unknown Action") == "other"


# --- normalize_senate_record ---

SENATOR_RECORD = {
    "first_name": "Jane",
    "last_name": "Smith",
    "office": "Smith, Jane (Senator [TX])",
    "ptr_link": "https://efdsearch.senate.gov/search/view/ptr/12345/",
    "date_recieved": "01/30/2024",
}

BASE_TXN = {
    "transaction_date": "01/15/2024",
    "owner": "Self",
    "ticker": "AAPL",
    "asset_description": "Apple Inc.",
    "asset_type": "Stock",
    "type": "Purchase",
    "amount": "$15,001 - $50,000",
    "comment": "",
}


def test_senate_record_basic():
    trade = normalize_senate_record(SENATOR_RECORD, BASE_TXN)
    assert trade["source"] == "senate"
    assert trade["filer"]["name"] == "Jane Smith"
    assert trade["filer"]["state"] == "TX"
    assert trade["asset"]["ticker"] == "AAPL"
    assert trade["asset"]["type"] == "stock"
    assert trade["transaction"]["type"] == "purchase"
    assert trade["transaction"]["transaction_date"] == "2024-01-15"
    assert trade["transaction"]["disclosure_date"] == "2024-01-30"


def test_senate_record_dash_dash_ticker():
    txn = {**BASE_TXN, "ticker": "--"}
    trade = normalize_senate_record(SENATOR_RECORD, txn)
    assert trade["asset"]["ticker"] == "--"


def test_senate_record_empty_ticker_becomes_none():
    txn = {**BASE_TXN, "ticker": ""}
    trade = normalize_senate_record(SENATOR_RECORD, txn)
    assert trade["asset"]["ticker"] is None


def test_senate_record_missing_transaction_date():
    txn = {**BASE_TXN, "transaction_date": ""}
    trade = normalize_senate_record(SENATOR_RECORD, txn)
    assert trade is not None
    assert trade["transaction"]["transaction_date"] is None


def test_senate_record_type_raw_preserved():
    txn = {**BASE_TXN, "asset_type": "Exchange Traded Fund"}
    trade = normalize_senate_record(SENATOR_RECORD, txn)
    assert trade["asset"]["type_raw"] == "Exchange Traded Fund"
    assert trade["asset"]["type"] == "etf"


def test_senate_flat_record():
    flat_txn = {
        "transaction_date": "01/15/2024",
        "owner": "Self",
        "ticker": "AAPL",
        "asset_description": "Apple Inc.",
        "asset_type": "Stock",
        "type": "Purchase",
        "amount": "$15,001 - $50,000",
        "comment": "",
        "senator": "Ron L Wyden",
        "ptr_link": "https://efdsearch.senate.gov/search/view/ptr/abc/",
    }
    trade = normalize_senate_flat(flat_txn)
    assert trade["source"] == "senate"
    assert trade["filer"]["name"] == "Ron L Wyden"
    assert trade["asset"]["ticker"] == "AAPL"
    assert trade["transaction"]["disclosure_date"] is None  # not in flat format


# --- normalize_house_record ---

HOUSE_META = {
    "doc_id": "20024542",
    "first": "John",
    "last": "Doe",
    "state_dst": "CA05",
    "filing_date": "2024-01-30",
    "year": 2024,
}

BASE_ROW = {
    "owner": "SP",
    "asset_name": "Apple Inc.",
    "ticker": "AAPL",
    "type_code": "ST",
    "transaction_type": "P",
    "transaction_date": "01/15/2024",
    "notification_date": "01/30/2024",
    "amount": "$15,001 - $50,000",
}


def test_house_record_basic():
    trade = normalize_house_record(BASE_ROW, HOUSE_META)
    assert trade is not None
    assert trade["source"] == "house"
    assert trade["filer"]["name"] == "John Doe"
    assert trade["filer"]["state"] == "CA"
    assert trade["asset"]["ticker"] == "AAPL"
    assert trade["asset"]["type"] == "stock"
    assert trade["asset"]["type_raw"] == "Stock"
    assert trade["transaction"]["type"] == "purchase"
    assert trade["transaction"]["disclosure_date"] == "2024-01-30"
    assert "ptr-pdfs/2024/20024542" in trade["filing_url"]


def test_house_record_owner_mapping():
    row = {**BASE_ROW, "owner": "SP"}
    trade = normalize_house_record(row, HOUSE_META)
    assert trade["transaction"]["owner"] == "Spouse"


def test_house_record_blank_row_returns_none():
    row = {**BASE_ROW, "ticker": None, "asset_name": ""}
    assert normalize_house_record(row, HOUSE_META) is None


def test_house_record_header_row_returns_none():
    row = {**BASE_ROW, "ticker": None, "asset_name": ""}
    assert normalize_house_record(row, HOUSE_META) is None


# --- deduplicate ---

def _make_trade(ticker="AAPL", tx_date="2024-01-15", tx_type="purchase", source="senate"):
    return {
        "source": source,
        "filer": {"name": "Jane Smith"},
        "asset": {"ticker": ticker},
        "transaction": {
            "type": tx_type,
            "transaction_date": tx_date,
            "amount_range": "$15,001 - $50,000",
        },
    }


def test_dedup_removes_exact_duplicate():
    t1 = _make_trade()
    t2 = _make_trade()  # identical
    result = deduplicate([t1, t2])
    assert len(result) == 1


def test_dedup_keeps_different_tickers():
    t1 = _make_trade(ticker="AAPL")
    t2 = _make_trade(ticker="MSFT")
    result = deduplicate([t1, t2])
    assert len(result) == 2


def test_dedup_keeps_different_dates():
    t1 = _make_trade(tx_date="2024-01-15")
    t2 = _make_trade(tx_date="2024-01-20")
    result = deduplicate([t1, t2])
    assert len(result) == 2


def test_dedup_assigns_id():
    t1 = _make_trade()
    result = deduplicate([t1])
    assert result[0]["id"].startswith("sha256:")


def test_dedup_no_cross_source_collision():
    # Same trade from two different sources shouldn't collapse
    t1 = _make_trade(source="senate")
    t2 = _make_trade(source="house")
    result = deduplicate([t1, t2])
    assert len(result) == 2


# --- make_trade_id ---

def test_trade_id_is_deterministic():
    t = _make_trade()
    id1 = make_trade_id(t)
    id2 = make_trade_id(t)
    assert id1 == id2


def test_trade_id_case_insensitive_filer_name():
    t1 = {**_make_trade(), "filer": {"name": "jane smith"}}
    t2 = {**_make_trade(), "filer": {"name": "JANE SMITH"}}
    assert make_trade_id(t1) == make_trade_id(t2)


def test_trade_id_case_insensitive_ticker():
    t1 = {**_make_trade(), "asset": {"ticker": "aapl"}}
    t2 = {**_make_trade(), "asset": {"ticker": "AAPL"}}
    assert make_trade_id(t1) == make_trade_id(t2)
