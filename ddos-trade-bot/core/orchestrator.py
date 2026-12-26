"""Multi-Agent Trading Orchestrator.

Coordinates agent execution, wires live Alpaca/data clients, manages
idempotency + 60-second symbol deduplication debounce, and runs the full
cycle from sensing to Telegram HITL and Alpaca execution.
"""

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, Optional, Set

import pandas as pd

from agents import (
    QuantRegimeAgent,
    TechnicalAgent,
    MacroSentimentAgent,
    CIOPortfolioAgent,
    RiskGuardianAgent,
    HITLGatewayAgent,
    ExecutionAgent,
    SupervisorAgent,
)
from broker.alpaca_client import AlpacaClient
from broker.order_executor import OrderExecutor
from broker.position_tracker import PositionTracker
from core.risk_manager import RiskManager
from core.state_models import (
    MarketRegimeState,
    MacroSentimentState,
    RegimeType,
    TechnicalSignal,
    TradeProposal,
    RiskDecision,
    HITLDecision,
    HITLStatus,
)
from data.feature_engineering import FeatureEngineer
from data.market_data import MarketDataFetcher
from tradingview.alert_parser import TradingViewAlert

logger = logging.getLogger(__name__)


class MultiAgentOrchestrator:
    """Master workflow coordinator for the multi-agent trading system."""

    def __init__(
        self,
        config: Dict[str, Any],
        mode: str = "paper",
        alpaca_client: Optional[AlpacaClient] = None,
        data_fetcher: Optional[MarketDataFetcher] = None,
        feature_engineer: Optional[FeatureEngineer] = None,
    ):
        self.config = config
        self.mode = mode.lower()

        # Broker & Market Data clients (paper=False strictly in live mode)
        if alpaca_client is not None:
            self.alpaca_client = alpaca_client
        else:
            broker_cfg = self.config.get("broker", {})
            cfg_paper = broker_cfg.get("paper_trading", True)
            paper_trading = False if self.mode == "live" else bool(cfg_paper)
            self.alpaca_client = AlpacaClient(paper_trading=paper_trading)

        trading_client = getattr(self.alpaca_client, "trading_client", None)
        self.data_fetcher = data_fetcher or MarketDataFetcher(self.alpaca_client)
        self.feature_engineer = feature_engineer or FeatureEngineer(
            volatility_window=int(self.config.get("hmm", {}).get("volatility_window", 20))
        )

        # Core components wired to real TradingClient when configured
        self.risk_manager = RiskManager(config=self.config.get("risk", {}))
        self.position_tracker = PositionTracker(client=trading_client)
        self.order_executor = OrderExecutor(trading_client=trading_client)

        # Specialized agents
        self.quant_agent = QuantRegimeAgent(config=self.config)
        self.tech_agent = TechnicalAgent(config=self.config)
        self.macro_agent = MacroSentimentAgent(config=self.config)
        self.cio_agent = CIOPortfolioAgent(config=self.config)
        self.risk_agent = RiskGuardianAgent(config=self.config)
        self.risk_agent.risk_manager = self.risk_manager

        self.hitl_agent = HITLGatewayAgent(config=self.config, mode=self.mode)
        self.execution_agent = ExecutionAgent(
            config=self.config,
            order_executor=self.order_executor,
            risk_manager=self.risk_manager,
        )
        self.supervisor_agent = SupervisorAgent(
            config=self.config,
            position_tracker=self.position_tracker,
            risk_manager=self.risk_manager,
        )

        # Deduplication & idempotency caches
        self.symbol_debounce_cache: Dict[str, datetime] = {}
        self.seen_idempotency_keys: Set[str] = set()
        self.debounce_seconds: int = 60

        # Cached OHLCV / HMM feature frame per symbol
        self._hmm_feature_cache: Dict[str, pd.DataFrame] = {}
        self._hmm_trained: bool = False

    async def initialize(self) -> None:
        """Initialize agents, reconcile broker state, and warm up HMM detector."""
        logger.info("Initializing MultiAgentOrchestrator (mode=%s)...", self.mode)
        await self.hitl_agent.initialize()

        if getattr(self.alpaca_client, "is_configured", False):
            await self.position_tracker.reconcile_with_alpaca()
            self.train_hmm()
        else:
            logger.warning(
                "Alpaca client not configured; running with mock broker and untrained HMM fallback."
            )

        logger.info("MultiAgentOrchestrator online.")

    def train_hmm(self, symbol: Optional[str] = None, lookback_days: int = 450) -> bool:
        """Fetch real historical bars from Alpaca and train the HMM regime detector."""
        if not getattr(self.alpaca_client, "is_configured", False):
            logger.info("Skipping HMM training: Alpaca data client not configured.")
            return False

        broker_cfg = self.config.get("broker", {})
        target_symbol = symbol or (broker_cfg.get("symbols") or ["SPY"])[0]
        timeframe = broker_cfg.get("timeframe", "1Day")
        end_date = datetime.utcnow()
        start_date = end_date - timedelta(days=lookback_days)

        try:
            bars = self.data_fetcher.fetch_historical(
                symbol=target_symbol,
                start_date=start_date,
                end_date=end_date,
                timeframe=timeframe,
            )
            if not self.data_fetcher.validate_data(bars, target_symbol):
                logger.warning("Historical bars invalid for %s; HMM remains untrained.", target_symbol)
                return False

            features = self.feature_engineer.compute_hmm_features(bars)
            is_valid, msg = self.feature_engineer.validate_features(features)
            if not is_valid:
                logger.warning("HMM features invalid for %s (%s); skipping training.", target_symbol, msg)
                return False

            self.quant_agent.train(features)
            self._hmm_feature_cache[target_symbol] = features
            self._hmm_trained = True
            logger.info("HMM trained on %d real bars for %s.", len(features), target_symbol)
            return True
        except Exception as exc:
            logger.error("Failed to train HMM on %s: %s", target_symbol, exc)
            return False

    def _get_hmm_features(self, symbol: str) -> Optional[pd.DataFrame]:
        """Retrieve latest real HMM feature matrix for symbol, falling back to benchmark cache."""
        timeframe = self.config.get("broker", {}).get("timeframe", "1Day")
        min_bars = max(int(self.config.get("hmm", {}).get("volatility_window", 20)) * 2, 40)

        if getattr(self.alpaca_client, "is_configured", False):
            try:
                latest = self.data_fetcher.fetch_latest(
                    [symbol], limit=max(min_bars, 100), timeframe=timeframe
                )
                bars = latest.get(symbol)
                if bars is not None and self.data_fetcher.validate_data(bars, symbol):
                    feats = self.feature_engineer.compute_hmm_features(bars)
                    is_valid, _ = self.feature_engineer.validate_features(feats)
                    if is_valid:
                        self._hmm_feature_cache[symbol] = feats
                        return feats
            except Exception as exc:
                logger.warning("Unable to fetch latest bars for HMM (%s): %s", symbol, exc)

        if symbol in self._hmm_feature_cache:
            return self._hmm_feature_cache[symbol]

        benchmark = (self.config.get("broker", {}).get("symbols") or ["SPY"])[0]
        return self._hmm_feature_cache.get(benchmark)

    def _get_live_price(self, symbol: str, fallback: Optional[float] = None) -> Optional[float]:
        """Fetch live executable price for post-approval HITL drift validation."""
        timeframe = self.config.get("broker", {}).get("timeframe", "1Day")
        if getattr(self.alpaca_client, "is_configured", False):
            live_price = self.data_fetcher.get_latest_price(symbol, timeframe=timeframe)
            if live_price is not None and live_price > 0:
                return live_price
        return fallback

    def _compute_idempotency_key(self, alert: TradingViewAlert) -> str:
        """Compute idempotency key from symbol, side, and bar timestamp."""
        bar_ts = alert.bar_timestamp or datetime.utcnow().strftime("%Y-%m-%dT%H:%M")
        return f"{alert.ticker.upper()}_{alert.to_order_side().value}_{bar_ts}"

    def _is_duplicate_or_debounced(self, alert: TradingViewAlert) -> Optional[str]:
        """Check idempotency key and 60-second symbol debounce window."""
        idempotency_key = self._compute_idempotency_key(alert)
        if idempotency_key in self.seen_idempotency_keys:
            return f"idempotency_key:{idempotency_key}"

        now = datetime.utcnow()
        last_time = self.symbol_debounce_cache.get(alert.ticker)
        if last_time and (now - last_time).total_seconds() < self.debounce_seconds:
            return "debounce_filter"

        self.seen_idempotency_keys.add(idempotency_key)
        self.symbol_debounce_cache[alert.ticker] = now
        return None

    async def process_external_tv_alert(self, alert: TradingViewAlert) -> Optional[Dict[str, Any]]:
        """Process an inbound TradingView alert webhook through the agent pipeline."""
        logger.info("Orchestrator received TradingView alert for %s (%s)", alert.ticker, alert.action.upper())

        # 1. Idempotency & 60-second deduplication check
        dup_reason = self._is_duplicate_or_debounced(alert)
        if dup_reason:
            logger.info("Duplicate signal suppressed for %s (%s)", alert.ticker, dup_reason)
            return {"status": "suppressed", "reason": dup_reason}

        # 2. Get current system state
        snapshot = self.position_tracker.get_snapshot(
            pending_hitl_capital=self.risk_manager.pending_hitl_capital
        )
        if snapshot.trading_halted:
            logger.warning("Trading halted; rejecting TradingView alert for %s", alert.ticker)
            return {"status": "rejected", "reason": "trading_halted"}

        # 3. Technical agent evaluates alert
        tech_signal: TechnicalSignal = await self.tech_agent.process({"tv_alert": alert})

        # 4. Sensing: Evaluate Macro
        macro_state: MacroSentimentState = await self.macro_agent.process({})

        # 5. HMM Regime state using real market features (no hardcoded placeholder matrix)
        regime_state: MarketRegimeState
        hmm_features = self._get_hmm_features(alert.ticker)
        if self._hmm_trained and hmm_features is not None and len(hmm_features) > 0:
            try:
                regime_state = await self.quant_agent.process({"features": hmm_features})
            except Exception as exc:
                logger.warning("HMM inference failed (%s); falling back to CHOPPY_NEUTRAL regime.", exc)
                regime_state = MarketRegimeState(
                    regime_id=1,
                    regime_label=RegimeType.CHOPPY_NEUTRAL,
                    confidence=0.50,
                    is_stable=False,
                )
        else:
            logger.warning(
                "HMM not trained or real features unavailable for %s; using conservative CHOPPY_NEUTRAL fallback.",
                alert.ticker,
            )
            regime_state = MarketRegimeState(
                regime_id=1,
                regime_label=RegimeType.CHOPPY_NEUTRAL,
                confidence=0.50,
                is_stable=False,
            )

        # 6. CIO Synthesis
        proposal: Optional[TradeProposal] = await self.cio_agent.process({
            "regime": regime_state,
            "macro": macro_state,
            "technical": tech_signal,
            "equity": snapshot.current_equity,
        })
        if not proposal:
            return {"status": "declined_by_cio"}

        # 7. Risk Guardian Check & Capital Lock
        risk_decision: Optional[RiskDecision] = await self.risk_agent.process({
            "proposal": proposal,
            "snapshot": snapshot,
        })
        if not risk_decision or not risk_decision.approved:
            return {
                "status": "vetoed_by_risk_guardian",
                "reasons": risk_decision.rejection_reasons if risk_decision else [],
            }

        # 8. Telegram HITL Gateway with live post-approval price-drift fetcher
        hitl_decision: Optional[HITLDecision] = await self.hitl_agent.process({
            "proposal": proposal,
            "risk_decision": risk_decision,
            "current_price": alert.price,
            "price_fetcher": lambda: self._get_live_price(alert.ticker, fallback=alert.price),
        })

        if not hitl_decision or hitl_decision.status not in (HITLStatus.APPROVED, HITLStatus.HALF_SIZE):
            # User rejected, timed out, or aborted on drift -> Release capital lock
            self.risk_manager.release_capital(proposal.proposal_id)
            return {
                "status": "rejected_by_hitl",
                "details": hitl_decision.status.value if hitl_decision else "unknown",
            }

        # 9. Broker Execution
        exec_result = await self.execution_agent.process({
            "proposal": proposal,
            "risk_decision": risk_decision,
            "hitl_decision": hitl_decision,
        })

        # 10. Update positions and state
        await self.supervisor_agent.process({})
        return exec_result
