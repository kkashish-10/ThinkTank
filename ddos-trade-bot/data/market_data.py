"""Market Data Fetching Module.

Retrieves historical and latest OHLCV bars from Alpaca (or any compatible
client exposing get_bars) with per-symbol TTL caching and validation.
"""

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Union

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

REQUIRED_COLUMNS = ("open", "high", "low", "close", "volume")

_SHORT_KEY_MAP = {
    "t": "timestamp",
    "o": "open",
    "h": "high",
    "l": "low",
    "c": "close",
    "v": "volume",
}


class MarketDataFetcher:
    """Fetches, normalizes, validates, and caches OHLCV market data."""

    def __init__(self, alpaca_client: Any, cache_ttl_seconds: int = 300):
        """Initialize the market data fetcher.

        Args:
            alpaca_client: AlpacaClient wrapper (or mock exposing get_bars).
            cache_ttl_seconds: Time-to-live for cached latest bar frames.
        """
        self.client = alpaca_client
        self.cache_ttl_seconds = cache_ttl_seconds
        self._data_cache: Dict[str, pd.DataFrame] = {}
        self._cache_timestamps: Dict[str, datetime] = {}

    def _normalize_bars(self, bars: Any) -> pd.DataFrame:
        """Convert bars from DataFrame, list of dicts, or alpaca-py objects to OHLCV DataFrame."""
        if bars is None:
            return pd.DataFrame(columns=list(REQUIRED_COLUMNS))

        if isinstance(bars, pd.DataFrame):
            df = bars.copy()
            # Handle MultiIndex returned by alpaca-py BarSet.df (symbol, timestamp)
            if isinstance(df.index, pd.MultiIndex):
                df = df.reset_index(level=0, drop=True)
            df = df.rename(columns={k: v for k, v in _SHORT_KEY_MAP.items() if k in df.columns})
            df.columns = [str(c).lower() for c in df.columns]
            if "timestamp" in df.columns:
                df["timestamp"] = pd.to_datetime(df["timestamp"])
                df = df.set_index("timestamp")
            elif not isinstance(df.index, pd.DatetimeIndex):
                df.index = pd.to_datetime(df.index)
        elif isinstance(bars, list):
            if len(bars) == 0:
                return pd.DataFrame(columns=list(REQUIRED_COLUMNS))
            rows = []
            for item in bars:
                if isinstance(item, dict):
                    row = {_SHORT_KEY_MAP.get(k, str(k).lower()): v for k, v in item.items()}
                else:
                    row = {
                        "timestamp": getattr(item, "timestamp", None),
                        "open": getattr(item, "open", None),
                        "high": getattr(item, "high", None),
                        "low": getattr(item, "low", None),
                        "close": getattr(item, "close", None),
                        "volume": getattr(item, "volume", None),
                    }
                rows.append(row)
            df = pd.DataFrame(rows)
            if "timestamp" in df.columns:
                df["timestamp"] = pd.to_datetime(df["timestamp"])
                df = df.set_index("timestamp")
        else:
            raise TypeError(f"Unsupported bars type: {type(bars)}")

        for col in REQUIRED_COLUMNS:
            if col not in df.columns:
                return pd.DataFrame(columns=list(REQUIRED_COLUMNS))
            df[col] = pd.to_numeric(df[col], errors="coerce")

        df = df[list(REQUIRED_COLUMNS)].sort_index()
        return df

    def _is_cache_valid(self, symbol: str) -> bool:
        """Return True if cached entry exists for symbol and is within TTL."""
        if symbol not in self._data_cache:
            return False
        cached_at = self._cache_timestamps.get(symbol)
        if cached_at is None:
            return False
        return (datetime.utcnow() - cached_at).total_seconds() < self.cache_ttl_seconds

    def fetch_historical(
        self,
        symbol: str,
        start_date: Union[datetime, str],
        end_date: Union[datetime, str],
        timeframe: str = "1Day",
    ) -> pd.DataFrame:
        """Fetch historical OHLCV bars for a symbol between start_date and end_date."""
        if not symbol:
            raise ValueError("symbol must be a non-empty string")
        if self.client is None:
            raise RuntimeError("MarketDataFetcher has no configured Alpaca client")

        bars = self.client.get_bars(
            symbol=symbol,
            timeframe=timeframe,
            start=start_date,
            end=end_date,
        )
        df = self._normalize_bars(bars)
        logger.debug("Fetched %d historical bars for %s (%s)", len(df), symbol, timeframe)
        return df

    def fetch_latest(
        self,
        symbols: List[str],
        limit: int = 100,
        timeframe: str = "1Day",
        use_cache: bool = True,
    ) -> Dict[str, pd.DataFrame]:
        """Fetch latest OHLCV bars for one or more symbols with TTL caching."""
        if not symbols:
            raise ValueError("symbols list must not be empty")
        if self.client is None:
            raise RuntimeError("MarketDataFetcher has no configured Alpaca client")

        results: Dict[str, pd.DataFrame] = {}
        for symbol in symbols:
            if use_cache and self._is_cache_valid(symbol) and len(self._data_cache[symbol]) >= limit:
                results[symbol] = self._data_cache[symbol].tail(limit).copy()
                continue

            bars = self.client.get_bars(
                symbol=symbol,
                timeframe=timeframe,
                limit=limit,
            )
            df = self._normalize_bars(bars)
            self._data_cache[symbol] = df
            self._cache_timestamps[symbol] = datetime.utcnow()
            results[symbol] = df.tail(limit).copy() if limit else df.copy()

        return results

    def get_latest_price(self, symbol: str, timeframe: str = "1Day") -> Optional[float]:
        """Fetch latest executable price for a symbol via live trade or latest bar close."""
        if self.client is None:
            return None

        if hasattr(self.client, "get_latest_price"):
            try:
                price = self.client.get_latest_price(symbol)
                if price is not None and float(price) > 0:
                    return float(price)
            except Exception as exc:
                logger.warning("get_latest_price failed for %s: %s", symbol, exc)

        try:
            latest = self.fetch_latest([symbol], limit=1, timeframe=timeframe, use_cache=False)
            df = latest.get(symbol)
            if df is not None and not df.empty:
                close = float(df["close"].iloc[-1])
                return close if close > 0 else None
        except Exception as exc:
            logger.warning("Fallback bar close lookup failed for %s: %s", symbol, exc)
        return None

    def validate_data(self, df: pd.DataFrame, symbol: str = "") -> bool:
        """Validate that an OHLCV DataFrame is non-empty and structurally sound."""
        if df is None or df.empty:
            logger.warning("Validation failed for %s: empty DataFrame", symbol)
            return False

        missing = [col for col in REQUIRED_COLUMNS if col not in df.columns]
        if missing:
            logger.warning("Validation failed for %s: missing columns %s", symbol, missing)
            return False

        numeric_values = df[list(REQUIRED_COLUMNS)].to_numpy(dtype=float)
        if np.isinf(numeric_values).any():
            logger.warning("Validation failed for %s: infinite values detected", symbol)
            return False

        if df[list(REQUIRED_COLUMNS)].isnull().all().any():
            logger.warning("Validation failed for %s: column contains only NaN values", symbol)
            return False

        if (df["close"].dropna() <= 0).any():
            logger.warning("Validation failed for %s: non-positive close prices detected", symbol)
            return False

        return True

    def clear_cache(self, symbol: Optional[str] = None) -> None:
        """Clear cached bars for a specific symbol, or all symbols if None."""
        if symbol is None:
            self._data_cache.clear()
            self._cache_timestamps.clear()
        else:
            self._data_cache.pop(symbol, None)
            self._cache_timestamps.pop(symbol, None)
