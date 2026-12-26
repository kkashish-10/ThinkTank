"""Feature Engineering Module.

Computes strictly causal (zero look-ahead) returns, rolling volatility,
trend indicators, and HMM / strategy feature matrices.
"""

from typing import Dict, Optional, Tuple

import numpy as np
import pandas as pd
import ta


class FeatureEngineer:
    """Computes causal quantitative features for HMM and strategy agents."""

    def __init__(self, volatility_window: int = 20):
        """Initialize FeatureEngineer.

        Args:
            volatility_window: Lookback window in bars for rolling volatility.
        """
        self.volatility_window = int(volatility_window)

    def compute_returns(self, close_series: pd.Series) -> pd.Series:
        """Compute strictly causal log returns from a close price series.

        First entry is NaN; non-positive prices produce NaN rather than inf.
        """
        close = pd.to_numeric(close_series, errors="coerce").astype(float)
        safe_close = close.where(close > 0)
        ratio = safe_close / safe_close.shift(1)
        returns = np.log(ratio.where(ratio > 0))
        returns = returns.replace([np.inf, -np.inf], np.nan)
        returns.name = "returns"
        return returns

    def compute_volatility(
        self,
        returns: pd.Series,
        window: Optional[int] = None,
    ) -> pd.Series:
        """Compute strictly causal rolling standard deviation of returns."""
        win = int(window if window is not None else self.volatility_window)
        if win < 2:
            win = 2
        vol = returns.rolling(window=win, min_periods=2).std()
        vol = vol.replace([np.inf, -np.inf], np.nan)
        vol.name = "volatility"
        return vol

    def compute_trend_indicators(self, df: pd.DataFrame) -> Dict[str, pd.Series]:
        """Compute causal trend and momentum indicators from OHLCV data."""
        close = pd.to_numeric(df["close"], errors="coerce").astype(float)
        high = pd.to_numeric(df["high"], errors="coerce").astype(float)
        low = pd.to_numeric(df["low"], errors="coerce").astype(float)

        sma_12 = close.rolling(window=12, min_periods=1).mean()
        sma_26 = close.rolling(window=26, min_periods=1).mean()
        ema_20 = close.ewm(span=20, adjust=False).mean()

        if len(df) >= 14:
            rsi = ta.momentum.RSIIndicator(close=close, window=14).rsi()
        else:
            rsi = pd.Series(50.0, index=df.index, name="rsi")

        if len(df) >= 26:
            macd_ind = ta.trend.MACD(close=close, window_slow=26, window_fast=12, window_sign=9)
            macd = macd_ind.macd()
            macd_signal = macd_ind.macd_signal()
        else:
            macd = sma_12 - sma_26
            macd_signal = macd.ewm(span=9, adjust=False).mean()

        if len(df) >= 14:
            atr = ta.volatility.AverageTrueRange(
                high=high, low=low, close=close, window=14
            ).average_true_range()
        else:
            atr = (high - low).rolling(window=max(1, len(df)), min_periods=1).mean()

        return {
            "rsi": rsi,
            "macd": macd,
            "macd_signal": macd_signal,
            "sma_12": sma_12,
            "sma_26": sma_26,
            "ema_20": ema_20,
            "atr": atr,
        }

    def compute_hmm_features(self, df: pd.DataFrame) -> pd.DataFrame:
        """Compute HMM observation matrix (returns, volatility) with zero look-ahead.

        Preserves exact row count matching df; fills causal warmup NaNs with 0.0
        (never backward-fills future values).
        """
        returns = self.compute_returns(df["close"])
        volatility = self.compute_volatility(returns, window=self.volatility_window)

        features = pd.DataFrame(
            {
                "returns": returns,
                "volatility": volatility,
            },
            index=df.index,
        )
        # Strictly causal fill: forward-fill then zero warmup (never bfill)
        features = features.replace([np.inf, -np.inf], np.nan).ffill().fillna(0.0)
        return features

    def compute_strategy_features(self, df: pd.DataFrame) -> pd.DataFrame:
        """Compute combined causal features for regime-aware strategy agents."""
        hmm_feats = self.compute_hmm_features(df)
        indicators = self.compute_trend_indicators(df)

        features = hmm_feats.copy()
        for name, series in indicators.items():
            features[name] = series

        features = features.replace([np.inf, -np.inf], np.nan).ffill().fillna(0.0)
        return features

    def validate_features(self, features: pd.DataFrame) -> Tuple[bool, str]:
        """Validate that a feature DataFrame is non-empty and free of NaN/inf."""
        if features is None or features.empty:
            return False, "Features DataFrame is empty"

        if features.isnull().any().any():
            return False, "Features contain NaN values"

        values = features.to_numpy(dtype=float)
        if np.isinf(values).any():
            return False, "Features contain infinite values"

        return True, "Features valid"
