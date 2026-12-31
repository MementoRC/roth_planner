"""Employer-stock market-quote fetcher (live-quote growth-projection feature, Part 1).

The ticker is the one configured for the household (``stock_ticker`` in
config/defaults.py, held in session as ``_stock_ticker``); callers pass it.

Pure engine module: network I/O is fine here (mirrors
``engine/portfolio_sync/client.py``), but this module must never import
streamlit — it is called from views, not the other way around.

``fetch_stock_quote`` NEVER raises: any network, HTTP, or parsing failure is
captured into ``QuoteResult.error`` so callers (a future Command Center
"refresh live quote" action) can surface a clean message instead of an
unhandled exception.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import requests  # type: ignore[import-untyped]

try:  # only importable inside Pyodide (the stlite browser build)
    from pyodide.ffi import JsException  # type: ignore[import-not-found,unused-ignore]
except ImportError:
    JsException = None

BROWSER_QUOTE_UNAVAILABLE = (
    "Live quote unavailable in the browser version — enter the price manually."
)

_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


@dataclass(frozen=True)
class QuoteResult:
    """Outcome of a single market-quote fetch attempt."""

    ticker: str
    price: float | None
    currency: str | None
    fetched_at: datetime | None
    detail: str
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.price is not None and self.error is None

    @property
    def browser_unavailable(self) -> bool:
        """True when the quote cannot be fetched because we run in the browser."""
        return self.error == BROWSER_QUOTE_UNAVAILABLE


def _network_errors() -> tuple[type[BaseException], ...]:
    """requests failures, plus Pyodide's JsException (browser CORS) when present."""
    if JsException is None:
        return (requests.RequestException,)
    return (requests.RequestException, JsException)


def fetch_stock_quote(
    ticker: str = "ACME",
    *,
    timeout: float = 5.0,
    session: Any = None,
) -> QuoteResult:
    """Fetch the current market price for *ticker* from Yahoo Finance.

    Never raises: any failure (network exception, non-200 response, missing
    or malformed JSON) is captured as a concise ``QuoteResult.error`` with
    ``price=None``. ``session`` defaults to the top-level ``requests`` module
    (tests monkeypatch it) but accepts anything exposing a ``.get(url,
    headers=, timeout=)`` method, e.g. a ``requests.Session``.
    """
    http = session or requests
    detail = f"Yahoo Finance {ticker}"
    url = _CHART_URL.format(ticker=ticker)

    if sys.platform == "emscripten":  # the browser blocks this request (CORS)
        return QuoteResult(
            ticker=ticker,
            price=None,
            currency=None,
            fetched_at=None,
            detail=detail,
            error=BROWSER_QUOTE_UNAVAILABLE,
        )

    try:
        resp = http.get(url, headers={"User-Agent": _USER_AGENT}, timeout=timeout)
    except _network_errors() as exc:
        is_browser_block = JsException is not None and isinstance(exc, JsException)
        return QuoteResult(
            ticker=ticker,
            price=None,
            currency=None,
            fetched_at=None,
            detail=detail,
            error=BROWSER_QUOTE_UNAVAILABLE if is_browser_block else str(exc),
        )

    if resp.status_code != 200:
        return QuoteResult(
            ticker=ticker,
            price=None,
            currency=None,
            fetched_at=None,
            detail=detail,
            error=f"HTTP {resp.status_code}",
        )

    try:
        payload = resp.json()
        meta = payload["chart"]["result"][0]["meta"]
        price = meta["regularMarketPrice"]
        currency = meta.get("currency")
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        return QuoteResult(
            ticker=ticker,
            price=None,
            currency=None,
            fetched_at=None,
            detail=detail,
            error=f"malformed response: {exc}",
        )

    if price is None:
        return QuoteResult(
            ticker=ticker,
            price=None,
            currency=currency,
            fetched_at=None,
            detail=detail,
            error="regularMarketPrice missing",
        )

    try:
        price_value = float(price)
    except (ValueError, TypeError) as exc:
        return QuoteResult(
            ticker=ticker,
            price=None,
            currency=currency,
            fetched_at=None,
            detail=detail,
            error=f"non-numeric price: {exc}",
        )

    return QuoteResult(
        ticker=ticker,
        price=price_value,
        currency=currency,
        fetched_at=datetime.now(UTC),
        detail=detail,
        error=None,
    )
