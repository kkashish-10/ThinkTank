"""Multi-Agent Trading Orchestrator.

Coordinates agent execution, wires live Alpaca/data clients, manages
idempotency + 60-second symbol/side deduplication debounce, and runs the full
cycle from sensing to Telegram HITL and Alpaca execution.
"""

import asyncio
import html
import logging
import threading
from collections import OrderedDict
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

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
    OrderSide,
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


def _parse_bool(value: Any, default: bool = True) -> bool:
    """Safely parse YAML booleans including string forms like 'false'."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "no", "")
    return bool(value)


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

        # Broker & Market Data clients: prevent silent live routing in paper mode
        if alpaca_client is not None:
            self.alpaca_client = alpaca_client
        else:
            broker_cfg = self.config.get("broker") or {}
            cfg_paper = _parse_bool(broker_cfg.get("paper_trading", True), default=True)
            if self.mode == "paper" and not cfg_paper:
                raise ValueError(
                    "Refusing to start in --mode paper while broker.paper_trading is false "
                    "in config/settings.yaml. Set paper_trading: true or run --mode live explicitly."
                )
            paper_trading = self.mode != "live"
            self.alpaca_client = AlpacaClient(paper_trading=paper_trading)

        trading_client = getattr(self.alpaca_client, "trading_client", None)
        self.data_fetcher = data_fetcher or MarketDataFetcher(self.alpaca_client)
        self.feature_engineer = feature_engineer or FeatureEngineer(
            volatility_window=int((self.config.get("hmm") or {}).get("volatility_window", 20))
        )

        # Core components wired to real TradingClient when configured
        self.risk_manager = RiskManager(config=self.config.get("risk") or {})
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

        # Bounded deduplication & idempotency caches
        self.symbol_debounce_cache: Dict[Tuple[str, OrderSide], datetime] = {}
        self.seen_idempotency_keys: "OrderedDict[str, datetime]" = OrderedDict()
        self.debounce_seconds: int = 60
        self.idempotency_ttl_seconds: int = 86400
        self.max_idempotency_keys: int = 10000

        # Thread-safe cached HMM feature frame per symbol and serialized trading client lock
        self._hmm_feature_cache: Dict[str, pd.DataFrame] = {}
        self._feature_cache_lock = threading.Lock()
        self._trading_lock = threading.Lock()
        self._pause_lock = threading.Lock()
        self._paused: bool = False
        self._hmm_trained: bool = False

        # Wire decoupled Telegram command providers and control callbacks
        self.hitl_agent.gateway.configure_callbacks(
            status_provider=self.get_status_summary,
            positions_provider=self.get_positions_summary,
            risk_provider=self.get_risk_summary,
            on_pause=self.pause_trading,
            on_resume=self.resume_trading,
            on_kill=self.activate_kill_switch,
        )

    def is_paused(self) -> bool:
        """Return True if new trade alert ingestion is paused via /pause."""
        with self._pause_lock:
            return self._paused

    def pause_trading(self) -> Dict[str, Any]:
        """Pause acceptance of new trade alerts without halting monitoring/exits."""
        with self._pause_lock:
            self._paused = True
        logger.info("Trading alert ingestion paused via control command.")
        return {
            "paused": True,
            "lockfile_exists": self.risk_manager.lockfile_path.exists(),
        }

    def resume_trading(self) -> Dict[str, Any]:
        """Resume acceptance of new trade alerts without silently deleting the emergency lockfile."""
        with self._pause_lock:
            self._paused = False
        lockfile_exists = self.risk_manager.lockfile_path.exists()
        if lockfile_exists:
            logger.warning(
                "Alerts unpaused, but emergency lockfile still exists at %s; new trades remain halted.",
                self.risk_manager.lockfile_path,
            )
        else:
            logger.info("Trading alert ingestion resumed via control command.")
        return {
            "paused": False,
            "lockfile_exists": lockfile_exists,
            "lockfile_path": str(self.risk_manager.lockfile_path),
        }

    def activate_kill_switch(self) -> Dict[str, Any]:
        """Activate emergency kill switch: pause in memory first, then write lockfile atomically."""
        import os
        import tempfile

        # Fail closed in memory immediately even if disk I/O fails
        with self._pause_lock:
            self._paused = True

        lockfile = self.risk_manager.lockfile_path
        tmp_path: Optional[str] = None
        try:
            lockfile.parent.mkdir(parents=True, exist_ok=True)
            payload = (
                f"HALTED: Emergency kill switch activated via Telegram /kill at "
                f"{datetime.utcnow().isoformat()}Z\n"
            )
            with tempfile.NamedTemporaryFile(
                mode="w",
                dir=lockfile.parent,
                prefix=f".{lockfile.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = tmp_file.name
                tmp_file.write(payload)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_path, lockfile)
            tmp_path = None
            logger.critical("EMERGENCY KILL SWITCH ACTIVATED: created lockfile %s", lockfile)
            return {
                "ok": True,
                "halted": True,
                "paused": True,
                "lockfile_path": str(lockfile),
            }
        except Exception as exc:
            logger.error("Failed to create emergency lockfile %s: %s", lockfile, exc)
            return {
                "ok": False,
                "halted": False,
                "paused": True,
                "error": str(exc),
                "lockfile_path": str(lockfile),
            }
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _evaluate_risk_state(self, snapshot: Any, lockfile_exists: bool) -> Dict[str, Any]:
        """Read-only circuit-breaker evaluation shared by /status and /risk."""
        daily_dd = snapshot.current_drawdown
        peak_dd = snapshot.peak_drawdown

        if lockfile_exists:
            halt_trading, reduce_size = True, False
            reason = f"Emergency lockfile exists ({self.risk_manager.lockfile_path.name}). Manual deletion required."
        elif peak_dd >= self.risk_manager.max_dd_from_peak:
            halt_trading, reduce_size = True, False
            reason = f"Peak drawdown {peak_dd:.2%} >= limit {self.risk_manager.max_dd_from_peak:.2%}"
        elif daily_dd >= self.risk_manager.daily_dd_halt:
            halt_trading, reduce_size = True, False
            reason = f"Daily drawdown {daily_dd:.2%} >= halt threshold {self.risk_manager.daily_dd_halt:.2%}"
        elif daily_dd >= self.risk_manager.daily_dd_reduce:
            halt_trading, reduce_size = False, True
            reason = f"Daily drawdown {daily_dd:.2%} >= reduce threshold {self.risk_manager.daily_dd_reduce:.2%}"
        else:
            halt_trading, reduce_size = False, False
            reason = "Drawdowns within safe thresholds"

        return {
            "halt_trading": halt_trading,
            "reduce_size": reduce_size,
            "reason": reason,
        }

    def get_status_summary(self) -> Dict[str, Any]:
        """Return thread-safe system status dictionary for Telegram /status and /help."""
        pending_capital = self.risk_manager.pending_hitl_capital
        snapshot = self.position_tracker.get_snapshot(pending_hitl_capital=pending_capital)
        lockfile_exists = self.risk_manager.lockfile_path.exists()
        risk_state = self._evaluate_risk_state(snapshot, lockfile_exists)
        return {
            "mode": self.mode,
            "trading_halted": snapshot.trading_halted or risk_state["halt_trading"],
            "lockfile_exists": lockfile_exists,
            "paused": self.is_paused(),
            "active_positions_count": len(snapshot.active_positions),
            "pending_proposals_count": len(self.hitl_agent.gateway.pending_futures),
            "hmm_trained": self._hmm_trained,
            "alpaca_connected": bool(getattr(self.alpaca_client, "is_configured", False)),
        }

    def get_positions_summary(self) -> List[Dict[str, Any]]:
        """Return thread-safe list of open position dicts for Telegram /positions."""
        pending_capital = self.risk_manager.pending_hitl_capital
        snapshot = self.position_tracker.get_snapshot(pending_hitl_capital=pending_capital)
        return [
            {
                "symbol": pos.symbol,
                "side": pos.side.value,
                "shares": pos.shares,
                "avg_entry_price": pos.avg_entry_price,
                "current_price": pos.current_price,
                "unrealized_pnl": pos.unrealized_pnl,
                "unrealized_pnl_pct": pos.unrealized_pnl_pct,
            }
            for pos in snapshot.active_positions.values()
        ]

    def get_risk_summary(self) -> Dict[str, Any]:
        """Return read-only risk metrics and circuit breaker status for Telegram /risk."""
        pending_capital = self.risk_manager.pending_hitl_capital
        snapshot = self.position_tracker.get_snapshot(pending_hitl_capital=pending_capital)
        lockfile_exists = self.risk_manager.lockfile_path.exists()
        risk_state = self._evaluate_risk_state(snapshot, lockfile_exists)
        halt_trading = risk_state["halt_trading"]
        reduce_size = risk_state["reduce_size"]

        return {
            "current_equity": snapshot.current_equity,
            "cash": snapshot.cash,
            "daily_drawdown": snapshot.current_drawdown,
            "peak_drawdown": snapshot.peak_drawdown,
            "pending_hitl_capital": pending_capital,
            "circuit_breaker_active": reduce_size or halt_trading,
            "halt_trading": halt_trading,
            "reduce_size": reduce_size,
            "reason": risk_state["reason"],
            "lockfile_exists": lockfile_exists,
            "lockfile_path": str(self.risk_manager.lockfile_path),
        }

    async def initialize(self) -> None:
        """Initialize agents, reconcile broker state, and warm up HMM detector."""
        logger.info("Initializing MultiAgentOrchestrator (mode=%s)...", self.mode)
        await self.hitl_agent.initialize()

        if getattr(self.alpaca_client, "is_configured", False):
            await asyncio.to_thread(self._reconcile_sync)
            await asyncio.to_thread(self.train_hmm)
        else:
            logger.warning(
                "Alpaca client not configured; running with mock broker and untrained HMM fallback."
            )

        logger.info("MultiAgentOrchestrator online.")

    def _reconcile_sync(self) -> None:
        """Run broker reconciliation serialized inside a worker thread."""
        with self._trading_lock:
            asyncio.run(self.position_tracker.reconcile_with_alpaca())

    def _execute_sync(
        self,
        proposal: TradeProposal,
        risk_decision: RiskDecision,
        hitl_decision: HITLDecision,
    ) -> Dict[str, Any]:
        """Run blocking order submission serialized inside a worker thread."""
        with self._trading_lock:
            return asyncio.run(
                self.execution_agent.process({
                    "proposal": proposal,
                    "risk_decision": risk_decision,
                    "hitl_decision": hitl_decision,
                })
            )

    def _supervise_sync(self) -> Any:
        """Run blocking supervisor reconciliation serialized inside a worker thread."""
        with self._trading_lock:
            return asyncio.run(self.supervisor_agent.process({}))

    def train_hmm(self, symbol: Optional[str] = None, lookback_days: int = 450) -> bool:
        """Fetch real historical bars from Alpaca and train the HMM regime detector."""
        if not getattr(self.alpaca_client, "is_configured", False):
            logger.info("Skipping HMM training: Alpaca data client not configured.")
            return False

        broker_cfg = self.config.get("broker") or {}
        raw_symbol = symbol or (broker_cfg.get("symbols") or ["SPY"])[0]
        target_symbol = raw_symbol.strip().upper()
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
            with self._feature_cache_lock:
                self._hmm_feature_cache[target_symbol] = features
            self._hmm_trained = True
            logger.info("HMM trained on %d real bars for %s.", len(features), target_symbol)
            return True
        except Exception as exc:
            logger.error("Failed to train HMM on %s: %s", target_symbol, exc)
            return False

    def _get_hmm_features(self, symbol: str) -> Optional[pd.DataFrame]:
        """Retrieve latest real HMM feature matrix for symbol, falling back to benchmark cache."""
        normalized_symbol = symbol.strip().upper()
        broker_cfg = self.config.get("broker") or {}
        timeframe = broker_cfg.get("timeframe", "1Day")
        min_bars = max(int((self.config.get("hmm") or {}).get("volatility_window", 20)) * 2, 40)

        if getattr(self.alpaca_client, "is_configured", False):
            try:
                latest = self.data_fetcher.fetch_latest(
                    [normalized_symbol], limit=max(min_bars, 100), timeframe=timeframe
                )
                bars = latest.get(normalized_symbol)
                if bars is not None and self.data_fetcher.validate_data(bars, normalized_symbol):
                    feats = self.feature_engineer.compute_hmm_features(bars)
                    is_valid, _ = self.feature_engineer.validate_features(feats)
                    if is_valid:
                        with self._feature_cache_lock:
                            self._hmm_feature_cache[normalized_symbol] = feats
                        return feats
            except Exception as exc:
                logger.warning("Unable to fetch latest bars for HMM (%s): %s", normalized_symbol, exc)

        with self._feature_cache_lock:
            if normalized_symbol in self._hmm_feature_cache:
                return self._hmm_feature_cache[normalized_symbol]

            benchmark = (broker_cfg.get("symbols") or ["SPY"])[0].strip().upper()
            if benchmark in self._hmm_feature_cache:
                logger.warning(
                    "Using benchmark (%s) HMM features as fallback for %s.", benchmark, normalized_symbol
                )
                return self._hmm_feature_cache[benchmark]
        return None

    def _get_live_price(self, symbol: str) -> Optional[float]:
        """Fetch live executable price for post-approval HITL drift validation.

        Returns None when unavailable so the HITL drift guard fails closed
        instead of silently computing 0.0% drift against the stale alert price.
        """
        normalized_symbol = symbol.strip().upper()
        timeframe = (self.config.get("broker") or {}).get("timeframe", "1Day")
        if not getattr(self.alpaca_client, "is_configured", False):
            return None
        try:
            live_price = self.data_fetcher.get_latest_price(normalized_symbol, timeframe=timeframe)
            if live_price is not None and live_price > 0:
                return float(live_price)
        except Exception as exc:
            logger.warning("Live price fetch failed for %s: %s", normalized_symbol, exc)
        return None

    def _prune_dedup_caches(self, now: datetime) -> None:
        """Evict expired idempotency keys and debounce entries to bound memory."""
        idempotency_cutoff = now - timedelta(seconds=self.idempotency_ttl_seconds)
        while self.seen_idempotency_keys:
            oldest_key, oldest_ts = next(iter(self.seen_idempotency_keys.items()))
            if oldest_ts < idempotency_cutoff or len(self.seen_idempotency_keys) >= self.max_idempotency_keys:
                self.seen_idempotency_keys.pop(oldest_key, None)
            else:
                break

        debounce_cutoff = now - timedelta(seconds=self.debounce_seconds)
        expired = [k for k, ts in self.symbol_debounce_cache.items() if ts < debounce_cutoff]
        for key in expired:
            del self.symbol_debounce_cache[key]

    def _compute_idempotency_key(self, alert: TradingViewAlert) -> str:
        """Compute normalized idempotency key from symbol, side, and bar timestamp."""
        bar_ts = alert.bar_timestamp or datetime.utcnow().strftime("%Y-%m-%dT%H:%M")
        return f"{alert.ticker.strip().upper()}_{alert.to_order_side().value}_{bar_ts}"

    def _is_duplicate_or_debounced(self, alert: TradingViewAlert) -> Optional[str]:
        """Check idempotency key and 60-second (symbol, side) debounce window."""
        now = datetime.utcnow()
        self._prune_dedup_caches(now)

        idempotency_key = self._compute_idempotency_key(alert)
        if idempotency_key in self.seen_idempotency_keys:
            return f"idempotency_key:{idempotency_key}"

        debounce_key = (alert.ticker.strip().upper(), alert.to_order_side())
        last_time = self.symbol_debounce_cache.get(debounce_key)
        if last_time and (now - last_time).total_seconds() < self.debounce_seconds:
            return "debounce_filter"

        self.seen_idempotency_keys[idempotency_key] = now
        self.symbol_debounce_cache[debounce_key] = now
        return None

    async def process_external_tv_alert(self, alert: TradingViewAlert) -> Optional[Dict[str, Any]]:
        """Process an inbound TradingView alert webhook through the agent pipeline."""
        symbol = alert.ticker.strip().upper()
        logger.info("Orchestrator received TradingView alert for %s (%s)", symbol, alert.action.upper())

        # 1. Get current system state and enforce halt/lockfile/pause gates BEFORE
        # committing dedup keys so suppressed alerts can be retried after /resume.
        snapshot = self.position_tracker.get_snapshot(
            pending_hitl_capital=self.risk_manager.pending_hitl_capital
        )
        if snapshot.trading_halted or self.risk_manager.lockfile_path.exists():
            logger.warning("Trading halted; rejecting TradingView alert for %s", symbol)
            return {"status": "rejected", "reason": "trading_halted"}

        if self.is_paused():
            logger.info("Bot is paused; suppressing TradingView alert for %s", symbol)
            await self.hitl_agent.notify(
                f"⏸ <b>Alert Suppressed (Paused)</b>: "
                f"{html.escape(alert.action.upper())} {html.escape(symbol)}"
            )
            return {"status": "paused", "reason": "bot_paused"}

        # 2. Idempotency & 60-second (symbol, side) deduplication check
        dup_reason = self._is_duplicate_or_debounced(alert)
        if dup_reason:
            logger.info("Duplicate signal suppressed for %s (%s)", symbol, dup_reason)
            return {"status": "suppressed", "reason": dup_reason}

        # 3. Technical agent evaluates alert
        tech_signal: TechnicalSignal = await self.tech_agent.process({"tv_alert": alert})

        # 4. Sensing: Evaluate Macro
        macro_state: MacroSentimentState = await self.macro_agent.process({})

        # 5. HMM Regime state using real market features (offloaded from event loop)
        regime_state: MarketRegimeState
        hmm_features = await asyncio.to_thread(self._get_hmm_features, symbol)
        if self._hmm_trained and hmm_features is not None and len(hmm_features) > 0:
            try:
                regime_state = await self.quant_agent.process({"features": hmm_features})
            except Exception as exc:
                logger.warning("HMM inference failed (%s); falling back to NEUTRAL_CHOPPY regime.", exc)
                regime_state = MarketRegimeState(
                    regime_id=1,
                    regime_label=RegimeType.NEUTRAL_CHOPPY,
                    confidence=0.50,
                    is_stable=False,
                )
        else:
            logger.warning(
                "HMM not trained or real features unavailable for %s; using conservative NEUTRAL_CHOPPY fallback.",
                symbol,
            )
            regime_state = MarketRegimeState(
                regime_id=1,
                regime_label=RegimeType.NEUTRAL_CHOPPY,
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
            reasons = risk_decision.rejection_reasons if risk_decision else ["No risk decision"]
            safe_reasons = "; ".join(html.escape(str(r)) for r in reasons) or "unspecified"
            await self.hitl_agent.notify(
                f"🛡️ <b>Risk Veto</b>: {html.escape(proposal.side.value)} {html.escape(symbol)}\n"
                f"• <b>Reason</b>: {safe_reasons}"
            )
            return {
                "status": "vetoed_by_risk_guardian",
                "reasons": risk_decision.rejection_reasons if risk_decision else [],
            }

        # 8. Telegram HITL Gateway with live post-approval price-drift fetcher
        try:
            hitl_decision: Optional[HITLDecision] = await self.hitl_agent.process({
                "proposal": proposal,
                "risk_decision": risk_decision,
                "current_price": alert.price,
                "price_fetcher": lambda: asyncio.to_thread(self._get_live_price, symbol),
            })
        except BaseException:
            self.risk_manager.release_capital(proposal.proposal_id)
            raise

        if not hitl_decision or hitl_decision.status not in (HITLStatus.APPROVED, HITLStatus.HALF_SIZE):
            self.risk_manager.release_capital(proposal.proposal_id)
            status_label = hitl_decision.status.value if hitl_decision else "unknown"
            if hitl_decision and hitl_decision.status in (
                HITLStatus.PRICE_DRIFT_ABORT,
                HITLStatus.TIMED_OUT,
            ):
                await self.hitl_agent.notify(
                    f"⚠️ <b>HITL Aborted</b>: {html.escape(proposal.side.value)} {html.escape(symbol)}\n"
                    f"• <b>Status</b>: <code>{html.escape(status_label)}</code>\n"
                    f"• <b>By</b>: <code>{html.escape(str(hitl_decision.decided_by))}</code>"
                )
            return {
                "status": "rejected_by_hitl",
                "details": status_label,
            }

        # Final pre-execution kill-switch check in case /kill ran during the HITL window
        if self.risk_manager.lockfile_path.exists():
            self.risk_manager.release_capital(proposal.proposal_id)
            logger.critical("Blocking approved order for %s: emergency lockfile detected before execution.", symbol)
            await self.hitl_agent.notify(
                f"🛑 <b>Execution Blocked (Kill Switch)</b>: {html.escape(proposal.side.value)} {html.escape(symbol)}"
            )
            return {"status": "rejected", "reason": "trading_halted"}

        # 9. Broker Execution (offloaded from event loop; ExecutionAgent releases capital lock)
        exec_result = await asyncio.to_thread(
            self._execute_sync, proposal, risk_decision, hitl_decision
        )

        # 10. Update positions and state (offloaded from event loop)
        await asyncio.to_thread(self._supervise_sync)

        if isinstance(exec_result, dict):
            exec_status = str(exec_result.get("status", "unknown"))
            lines = [
                f"📦 <b>Execution Outcome</b>: {html.escape(proposal.side.value)} {html.escape(symbol)}",
                f"• <b>Status</b>: <code>{html.escape(exec_status)}</code>",
            ]
            if exec_result.get("shares") is not None:
                lines.append(f"• <b>Shares</b>: <code>{html.escape(str(exec_result.get('shares')))}</code>")
            if exec_result.get("order_id"):
                lines.append(f"• <b>Order ID</b>: <code>{html.escape(str(exec_result.get('order_id')))}</code>")
            if exec_result.get("reason"):
                lines.append(f"• <b>Reason</b>: {html.escape(str(exec_result.get('reason')))}")
            await self.hitl_agent.notify("\n".join(lines))

        return exec_result
