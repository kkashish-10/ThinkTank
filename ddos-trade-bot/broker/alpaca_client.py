"""Alpaca Broker API Client (alpaca-py).

Wraps alpaca-py TradingClient and StockHistoricalDataClient for account info,
positions, asset checks, latest prices, and historical/latest OHLCV bars.
Supports both paper trading and live trading modes.
"""

import logging
import os
from datetime import datetime, timedelta
from typing import Any, List, Optional, Union

import pandas as pd
from alpaca.common.enums import Sort
from alpaca.data.enums import DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest, StockLatestTradeRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.trading.client import TradingClient

logger = logging.getLogger(__name__)


def _parse_data_feed(feed: Optional[str]) -> Optional[DataFeed]:
    """Parse optional Alpaca data feed string ('iex' or 'sip')."""
    if not feed:
        return None
    normalized = feed.strip().lower()
    if normalized == "iex":
        return DataFeed.IEX
    if normalized == "sip":
        return DataFeed.SIP
    raise ValueError(f"Unsupported Alpaca data feed: {feed}")


def _parse_timeframe(timeframe: Union[str, TimeFrame]) -> TimeFrame:
    """Convert common timeframe strings into alpaca-py TimeFrame objects."""
    if isinstance(timeframe, TimeFrame):
        return timeframe

    tf = str(timeframe).strip().lower()
    mapping = {
        "1min": TimeFrame(1, TimeFrameUnit.Minute),
        "1m": TimeFrame(1, TimeFrameUnit.Minute),
        "5min": TimeFrame(5, TimeFrameUnit.Minute),
        "5m": TimeFrame(5, TimeFrameUnit.Minute),
        "15min": TimeFrame(15, TimeFrameUnit.Minute),
        "15m": TimeFrame(15, TimeFrameUnit.Minute),
        "30min": TimeFrame(30, TimeFrameUnit.Minute),
        "30m": TimeFrame(30, TimeFrameUnit.Minute),
        "1h": TimeFrame(1, TimeFrameUnit.Hour),
        "1hour": TimeFrame(1, TimeFrameUnit.Hour),
        "1d": TimeFrame(1, TimeFrameUnit.Day),
        "1day": TimeFrame(1, TimeFrameUnit.Day),
        "day": TimeFrame(1, TimeFrameUnit.Day),
    }
    if tf in mapping:
        return mapping[tf]
    raise ValueError(f"Unsupported timeframe: {timeframe}")


def _to_datetime(value: Optional[Union[datetime, str]]) -> Optional[datetime]:
    """Parse ISO string timestamps into datetime objects."""
    if value is None or isinstance(value, datetime):
        return value
    return pd.to_datetime(value).to_pydatetime()


def _is_placeholder(value: str) -> bool:
    """Detect template values from .env.example."""
    cleaned = value.strip().lower()
    return (not cleaned) or cleaned.startswith("your_") or cleaned.endswith("_here")


class AlpacaClient:
    """Unified alpaca-py wrapper for trading and market data."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        secret_key: Optional[str] = None,
        paper_trading: Optional[bool] = None,
        data_feed: Optional[str] = None,
    ):
        """Initialize Alpaca trading and historical data clients.

        Falls back to ALPACA_API_KEY, ALPACA_SECRET_KEY, ALPACA_PAPER, and
        ALPACA_DATA_FEED environment variables when explicit values are omitted.
        """
        self.api_key = api_key if api_key is not None else os.getenv("ALPACA_API_KEY", "")
        self.secret_key = secret_key if secret_key is not None else os.getenv("ALPACA_SECRET_KEY", "")
        self.data_feed = _parse_data_feed(
            data_feed if data_feed is not None else os.getenv("ALPACA_DATA_FEED")
        )

        if paper_trading is None:
            self.paper_trading = os.getenv("ALPACA_PAPER", "true").strip().lower() not in (
                "false", "0", "no"
            )
        else:
            self.paper_trading = bool(paper_trading)

        self.trading_client: Optional[TradingClient] = None
        self.data_client: Optional[StockHistoricalDataClient] = None

        if _is_placeholder(self.api_key) or _is_placeholder(self.secret_key):
            logger.warning(
                "Alpaca API credentials not configured; AlpacaClient initialized in offline/dry-run mode"
            )
            return

        self.trading_client = TradingClient(
            api_key=self.api_key,
            secret_key=self.secret_key,
            paper=self.paper_trading,
        )
        self.data_client = StockHistoricalDataClient(
            api_key=self.api_key,
            secret_key=self.secret_key,
        )
        mode_label = "PAPER" if self.paper_trading else "LIVE"
        logger.info("AlpacaClient initialized in %s mode.", mode_label)

    @property
    def is_configured(self) -> bool:
        """Return True when both trading and data clients are initialized."""
        return self.trading_client is not None and self.data_client is not None

    def get_account(self) -> Any:
        """Get current Alpaca account information."""
        if not self.trading_client:
            raise RuntimeError("Alpaca trading client is not configured")
        return self.trading_client.get_account()

    def get_positions(self) -> List[Any]:
        """Get all open positions from Alpaca."""
        if not self.trading_client:
            raise RuntimeError("Alpaca trading client is not configured")
        return self.trading_client.get_all_positions()

    def get_asset(self, symbol: str) -> Any:
        """Fetch asset metadata (including easy-to-borrow flag)."""
        if not self.trading_client:
            raise RuntimeError("Alpaca trading client is not configured")
        return self.trading_client.get_asset(symbol)

    def get_bars(
        self,
        symbol: str,
        timeframe: Union[str, TimeFrame] = "1Day",
        start: Optional[Union[datetime, str]] = None,
        end: Optional[Union[datetime, str]] = None,
        limit: Optional[int] = None,
    ) -> pd.DataFrame:
        """Fetch OHLCV bars for a symbol via alpaca-py StockHistoricalDataClient."""
        if not self.data_client:
            raise RuntimeError("Alpaca data client is not configured")

        tf = _parse_timeframe(timeframe)
        start_dt = _to_datetime(start)
        end_dt = _to_datetime(end)
        sort_order = Sort.ASC

        # When fetching latest bars (limit without start), request DESC so Alpaca
        # returns the newest bars instead of the oldest bars in the lookback window.
        if start_dt is None and limit is not None:
            lookback_days = max(int(limit) * 2, 10)
            start_dt = datetime.utcnow() - timedelta(days=lookback_days)
            sort_order = Sort.DESC

        req_kwargs = {
            "symbol_or_symbols": symbol,
            "timeframe": tf,
            "start": start_dt,
            "end": end_dt,
            "limit": limit,
            "sort": sort_order,
        }
        if self.data_feed is not None:
            req_kwargs["feed"] = self.data_feed

        request = StockBarsRequest(**req_kwargs)
        bar_set = self.data_client.get_stock_bars(request)
        df = bar_set.df
        if df is None or df.empty:
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])

        if isinstance(df.index, pd.MultiIndex):
            df = df.xs(symbol, level=0) if symbol in df.index.get_level_values(0) else df.reset_index(level=0, drop=True)

        cols = [c for c in ("open", "high", "low", "close", "volume") if c in df.columns]
        # Always restore ascending chronological order for causal feature computation
        return df[cols].sort_index()

    def get_market_data(
        self,
        symbol: str,
        timeframe: Union[str, TimeFrame] = "1Day",
        limit: Optional[int] = None,
    ) -> pd.DataFrame:
        """Alias for fetching recent OHLCV bars for a symbol."""
        return self.get_bars(symbol=symbol, timeframe=timeframe, limit=limit)

    def get_latest_price(self, symbol: str) -> Optional[float]:
        """Fetch the latest trade price for a symbol via alpaca-py."""
        if not self.data_client:
            return None

        request = StockLatestTradeRequest(symbol_or_symbols=symbol)
        trades = self.data_client.get_stock_latest_trade(request)
        trade = trades.get(symbol)
        if trade is None:
            return None
        price = float(trade.price)
        return price if price > 0 else None
