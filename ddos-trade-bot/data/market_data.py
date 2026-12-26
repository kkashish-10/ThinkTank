"""Market Data Fetching Module.

Retrieves historical and latest OHLCV bars from Alpaca (or any compatible
client exposing get_bars) with thread-safe per-(symbol, timeframe) TTL caching
and validation.
"""

import logging
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple, Union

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
        self._data_cache: Dict[Tuple[str, str], pd.DataFrame] = {}
        self._cache_timestamps: Dict[Tuple[str, str], datetime] = {}
        self._cache_lock = threading.Lock()

    def _normalize_bars(self, bars: Any, symbol: Optional[str] = None) -> pd.DataFrame:
        """Convert bars from DataFrame, list of dicts, or alpaca-py objects to OHLCV DataFrame."""
        if bars is None:
            return pd.DataFrame(columns=list(REQUIRED_COLUMNS))

        normalized_symbol = symbol.strip().upper() if symbol else None

        if isinstance(bars, pd.DataFrame):
            df = bars.copy()
            # Handle MultiIndex returned by alpaca-py BarSet.df (symbol, timestamp)
            if isinstance(df.index, pd.MultiIndex):
                level0 = df.index.get_level_values(0)
                if normalized_symbol is not None:
                    if normalized_symbol in level0:
                        df = df.xs(normalized_symbol, level=0)
                    else:
                        return pd.DataFrame(columns=list(REQUIRED_COLUMNS))
                elif len(level0.unique()) == 1:
                    df = df.reset_index(level=0, drop=True)
                else:
                    return pd.DataFrame(columns=list(REQUIRED_COLUMNS))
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

    def _is_cache_valid_unlocked(self, cache_key: Tuple[str, str]) -> bool:
        """Return True if cached entry exists for (symbol, timeframe) and is within TTL."""
        if cache_key not in self._data_cache:
            return False
        cached_at = self._cache_timestamps.get(cache_key)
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
        normalized_symbol = symbol.strip().upper() if symbol else ""
        if not normalized_symbol:
            raise ValueError("symbol must be a non-empty string")
        if self.client is None:
            raise RuntimeError("MarketDataFetcher has no configured Alpaca client")

        bars = self.client.get_bars(
            symbol=normalized_symbol,
            timeframe=timeframe,
            start=start_date,
            end=end_date,
        )
        df = self._normalize_bars(bars, symbol=normalized_symbol)
        logger.debug("Fetched %d historical bars for %s (%s)", len(df), normalized_symbol, timeframe)
        return df

    def fetch_latest(
        self,
        symbols: List[str],
        limit: Optional[int] = 100,
        timeframe: str = "1Day",
        use_cache: bool = True,
    ) -> Dict[str, pd.DataFrame]:
        """Fetch latest OHLCV bars for one or more symbols with thread-safe TTL caching."""
        if not symbols:
            raise ValueError("symbols list must not be empty")
        if self.client is None:
            raise RuntimeError("MarketDataFetcher has no configured Alpaca client")

        results: Dict[str, pd.DataFrame] = {}
        for raw_symbol in symbols:
            symbol = raw_symbol.strip().upper() if raw_symbol else ""
            if not symbol:
                raise ValueError("Each symbol in symbols must be a non-empty string")
            cache_key = (symbol, timeframe)

            if use_cache:
                with self._cache_lock:
                    if self._is_cache_valid_unlocked(cache_key):
                        cached = self._data_cache[cache_key]
                        if limit is None or len(cached) >= limit:
                            results[symbol] = cached.tail(limit).copy() if limit is not None else cached.copy()
                            continue

            bars = self.client.get_bars(
                symbol=symbol,
                timeframe=timeframe,
                limit=limit,
            )
            df = self._normalize_bars(bars, symbol=symbol)
            # Only populate cache on cache-enabled calls and non-empty frames so
            # use_cache=False price lookups (limit=1) never evict larger cached windows.
            if use_cache and not df.empty:
                with self._cache_lock:
                    self._data_cache[cache_key] = df
                    self._cache_timestamps[cache_key] = datetime.utcnow()
            results[symbol] = df.tail(limit).copy() if limit is not None else df.copy()

        return results

    def get_latest_price(self, symbol: str, timeframe: str = "1Day") -> Optional[float]:
        """Fetch latest executable price for a symbol via live trade or latest bar close."""
        if self.client is None:
            return None

        normalized_symbol = symbol.strip().upper()
        if hasattr(self.client, "get_latest_price"):
            try:
                price = self.client.get_latest_price(normalized_symbol)
                if price is not None and float(price) > 0:
                    return float(price)
            except Exception as exc:
                logger.warning("get_latest_price failed for %s: %s", normalized_symbol, exc)

        try:
            latest = self.fetch_latest([normalized_symbol], limit=1, timeframe=timeframe, use_cache=False)
            df = latest.get(normalized_symbol)
            if df is not None and not df.empty:
                close = float(df["close"].iloc[-1])
                return close if close > 0 else None
        except Exception as exc:
            logger.warning("Fallback bar close lookup failed for %s: %s", normalized_symbol, exc)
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

        try:
            numeric_values = df[list(REQUIRED_COLUMNS)].to_numpy(dtype=float)
        except (TypeError, ValueError):
            logger.warning("Validation failed for %s: non-numeric values in OHLCV columns", symbol)
            return False

        if np.isnan(numeric_values).any():
            logger.warning("Validation failed for %s: NaN values detected", symbol)
            return False

        if np.isinf(numeric_values).any():
            logger.warning("Validation failed for %s: infinite values detected", symbol)
            return False

        if (df["close"] <= 0).any():
            logger.warning("Validation failed for %s: non-positive close prices detected", symbol)
            return False

        return True

    def clear_cache(self, symbol: Optional[str] = None) -> None:
        """Clear cached bars for a specific symbol (all timeframes), or all symbols if None."""
        with self._cache_lock:
            if symbol is None:
                self._data_cache.clear()
                self._cache_timestamps.clear()
            else:
                normalized_symbol = symbol.strip().upper()
                keys_to_drop = [k for k in self._data_cache if k[0] == normalized_symbol]
                for key in keys_to_drop:
                    self._data_cache.pop(key, None)
                    self._cache_timestamps.pop(key, None)
