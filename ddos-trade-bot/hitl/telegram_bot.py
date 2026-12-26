"""Telegram Human-in-the-Loop (HITL) Interactive Gateway.

Provides async mobile approval with inline keyboard buttons,
sender authorization for callbacks and bot commands, proactive HTML
notifications, 300-second auto-expiration timeout, HTML-escaped
cards, and fail-closed live post-approval 0.3% price-drift protection.
"""

import asyncio
import html
import inspect
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

from core.state_models import TradeProposal, RiskDecision, HITLDecision, HITLStatus

logger = logging.getLogger(__name__)

PriceFetcher = Callable[[], Union[Optional[float], Awaitable[Optional[float]]]]
StatusProvider = Callable[[], Union[Dict[str, Any], Awaitable[Dict[str, Any]]]]
PositionsProvider = Callable[[], Union[List[Dict[str, Any]], Awaitable[List[Dict[str, Any]]]]]
RiskProvider = Callable[[], Union[Dict[str, Any], Awaitable[Dict[str, Any]]]]
ActionCallback = Callable[[], Union[Dict[str, Any], Awaitable[Dict[str, Any]]]]


def _is_placeholder(value: str) -> bool:
    cleaned = (value or "").strip().lower()
    return (not cleaned) or cleaned.startswith("your_") or cleaned.endswith("_here")


class TelegramHITLGateway:
    """Manages mobile trade authorizations, commands, and alerts via Telegram Bot API."""

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        timeout_seconds: int = 300,
        max_slippage_pct: float = 0.003,
        allow_auto_mock: bool = True,
        poll_interval_seconds: float = 2.0,
        status_provider: Optional[StatusProvider] = None,
        positions_provider: Optional[PositionsProvider] = None,
        risk_provider: Optional[RiskProvider] = None,
        on_pause: Optional[ActionCallback] = None,
        on_resume: Optional[ActionCallback] = None,
        on_kill: Optional[ActionCallback] = None,
    ):
        self.bot_token = (bot_token or "").strip()
        self.chat_id = str(chat_id or "").strip()
        self.timeout_seconds = timeout_seconds
        self.max_slippage_pct = max_slippage_pct
        self.allow_auto_mock = allow_auto_mock
        self.poll_interval_seconds = float(poll_interval_seconds)

        self.status_provider = status_provider
        self.positions_provider = positions_provider
        self.risk_provider = risk_provider
        self.on_pause = on_pause
        self.on_resume = on_resume
        self.on_kill = on_kill

        self.app: Optional[Application] = None
        self.pending_futures: Dict[str, asyncio.Future] = {}
        self._is_running = False

    def configure_callbacks(
        self,
        status_provider: Optional[StatusProvider] = None,
        positions_provider: Optional[PositionsProvider] = None,
        risk_provider: Optional[RiskProvider] = None,
        on_pause: Optional[ActionCallback] = None,
        on_resume: Optional[ActionCallback] = None,
        on_kill: Optional[ActionCallback] = None,
    ) -> None:
        """Attach decoupled state providers and control callbacks for bot commands."""
        if status_provider is not None:
            self.status_provider = status_provider
        if positions_provider is not None:
            self.positions_provider = positions_provider
        if risk_provider is not None:
            self.risk_provider = risk_provider
        if on_pause is not None:
            self.on_pause = on_pause
        if on_resume is not None:
            self.on_resume = on_resume
        if on_kill is not None:
            self.on_kill = on_kill

    async def initialize(self) -> None:
        """Initialize the Telegram application and await polling startup."""
        if _is_placeholder(self.bot_token) or _is_placeholder(self.chat_id):
            if not self.allow_auto_mock:
                raise RuntimeError(
                    "Telegram HITL credentials (TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID) are required "
                    "when auto-mock is disabled (e.g. live trading mode)."
                )
            logger.warning("Telegram bot credentials not configured; HITL gateway running in mock/auto mode")
            return

        app = Application.builder().token(self.bot_token).build()
        app.add_handler(CallbackQueryHandler(self._handle_callback))
        app.add_handler(CommandHandler("help", self._handle_help))
        app.add_handler(CommandHandler("status", self._handle_status))
        app.add_handler(CommandHandler("positions", self._handle_positions))
        app.add_handler(CommandHandler("risk", self._handle_risk))
        app.add_handler(CommandHandler("pause", self._handle_pause))
        app.add_handler(CommandHandler("resume", self._handle_resume))
        app.add_handler(CommandHandler("kill", self._handle_kill))
        self.app = app
        try:
            await app.initialize()
            await app.start()
            # Await start_polling so invalid tokens / polling conflicts surface immediately
            await app.updater.start_polling(poll_interval=self.poll_interval_seconds)
            self._is_running = True
            logger.info("Telegram HITL Gateway initialized and polling for callbacks and commands.")
        except Exception:
            await self.shutdown()
            raise

    def format_proposal_message(self, proposal: TradeProposal, decision: RiskDecision) -> str:
        """Build HTML-escaped proposal card safe for arbitrary thesis/symbol strings."""
        action_emoji = "🟢" if proposal.side.value == "BUY" else "🔴"
        notional = decision.approved_shares * proposal.entry_target_price

        safe_side = html.escape(str(proposal.side.value))
        safe_symbol = html.escape(str(proposal.symbol))
        safe_thesis = html.escape(str(proposal.thesis_summary))

        text = (
            f"🚨 <b>TRADE PROPOSAL: {safe_side} {safe_symbol}</b> {action_emoji}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Thesis</b>: {safe_thesis}\n"
            f"• <b>Entry Target</b>: <code>${proposal.entry_target_price:,.2f}</code>\n"
            f"• <b>Stop Loss</b>: <code>${decision.stop_loss_required:,.2f}</code>\n"
            f"• <b>Take Profit</b>: <code>${proposal.take_profit_price:,.2f}</code>\n"
            f"• <b>Approved Shares</b>: <code>{decision.approved_shares}</code> (<code>${notional:,.2f}</code>)\n"
            f"• <b>Account Risk</b>: <code>${decision.risk_dollars:,.2f}</code> (<code>{decision.risk_pct_equity:.2%}</code> equity)\n"
            f"• <b>Risk Clearance</b>: <b>PASSED</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"⏱ <i>Auto-expires in {self.timeout_seconds} seconds</i>"
        )
        return text

    async def _safe_edit_message(self, sent_msg, text: str) -> None:
        """Best-effort Telegram message update so UI errors never mask HITL decisions."""
        if sent_msg is None:
            return
        try:
            await sent_msg.edit_text(text, parse_mode="HTML")
        except Exception as exc:
            logger.warning("Failed to edit Telegram HITL message: %s", exc)

    async def _resolve_post_approval_price(
        self,
        fallback_price: float,
        price_fetcher: Optional[PriceFetcher],
    ) -> Optional[float]:
        """Fetch live price after user confirmation for accurate slippage/drift check.

        When price_fetcher is provided, returns None on failure so callers fail closed
        rather than comparing against a stale pre-approval price.
        """
        if price_fetcher is None:
            return fallback_price
        try:
            fetched = price_fetcher()
            if inspect.isawaitable(fetched):
                fetched = await fetched
            if fetched is not None and float(fetched) > 0:
                return float(fetched)
        except Exception as exc:
            logger.warning("Live price fetch failed during HITL drift check: %s", exc)
        return None

    def _is_authorized_callback(self, update: Update) -> bool:
        """Verify callback originated from the configured chat/user ID."""
        if not self.chat_id:
            return False
        query = update.callback_query
        if query is None:
            return False

        msg = getattr(query, "message", None)
        msg_chat_id = str(getattr(msg, "chat_id", "")) if msg is not None else ""

        # Group chats use negative numeric IDs; match message chat_id in that case.
        if self.chat_id.startswith("-"):
            return msg_chat_id == self.chat_id

        # DM mode: require BOTH sender user_id and chat_id to match so bot never
        # leaks portfolio actions/responses if added to a group containing the operator.
        user = getattr(query, "from_user", None)
        user_id = str(getattr(user, "id", "")) if user is not None else ""
        return user_id == self.chat_id and msg_chat_id == self.chat_id

    def _is_authorized_message(self, update: Update) -> bool:
        """Verify command message originated from the configured chat/user ID."""
        if not self.chat_id:
            return False
        message = getattr(update, "message", None)
        if message is None:
            return False

        msg_chat_id = str(getattr(message, "chat_id", ""))

        # Group chats use negative numeric IDs; match message chat_id in that case.
        if self.chat_id.startswith("-"):
            return msg_chat_id == self.chat_id

        # DM mode: require BOTH sender user_id and chat_id to match so private
        # portfolio commands never reply into a shared/public group chat.
        user = getattr(message, "from_user", None)
        user_id = str(getattr(user, "id", "")) if user is not None else ""
        return user_id == self.chat_id and msg_chat_id == self.chat_id

    def _authorize_command(self, update: Update, command_name: str) -> bool:
        """Validate command sender and log unauthorized attempts without leaking data."""
        if not self._is_authorized_message(update):
            msg = getattr(update, "message", None)
            sender_id = getattr(getattr(msg, "from_user", None), "id", "unknown")
            msg_chat_id = getattr(msg, "chat_id", "unknown")
            logger.warning(
                "Rejected unauthorized Telegram command /%s from user_id=%s chat_id=%s",
                command_name,
                sender_id,
                msg_chat_id,
            )
            return False
        return True

    async def _invoke_callback(self, callback: Callable[[], Any]) -> Any:
        """Call a sync or async provider/control callback."""
        result = callback()
        if inspect.isawaitable(result):
            return await result
        return result

    async def _safe_reply(self, update: Update, text: str) -> None:
        """Best-effort HTML reply so Telegram errors never crash the trading loop."""
        message = getattr(update, "message", None)
        if message is None:
            return
        try:
            await message.reply_text(text, parse_mode="HTML")
        except Exception as exc:
            logger.warning("Failed to send Telegram command reply: %s", exc)

    async def send_notification(self, text: str) -> bool:
        """Send a proactive HTML notification to the configured chat.

        Returns False safely when unconfigured, not running, or on API errors.
        Callers must HTML-escape dynamic values embedded in ``text``.
        """
        if not self._is_running or not self.app or _is_placeholder(self.chat_id):
            logger.debug("Skipping Telegram notification: gateway not running or chat_id unconfigured.")
            return False
        try:
            await self.app.bot.send_message(
                chat_id=self.chat_id,
                text=text,
                parse_mode="HTML",
            )
            return True
        except Exception as exc:
            logger.warning("Failed to send Telegram notification: %s", exc)
            return False

    async def request_approval(
        self,
        proposal: TradeProposal,
        decision: RiskDecision,
        current_market_price: float,
        price_fetcher: Optional[PriceFetcher] = None,
    ) -> HITLDecision:
        """Send proposal to Telegram and await user callback, timeout, and post-approval drift check."""
        if not self._is_running or not self.app:
            if not self.allow_auto_mock:
                raise RuntimeError(
                    f"Cannot auto-approve proposal {proposal.proposal_id}: "
                    "Telegram HITL gateway is not running and auto-mock is disabled."
                )
            logger.info("Telegram gateway unconfigured: auto-approving proposal %s", proposal.proposal_id)
            return HITLDecision(
                proposal_id=proposal.proposal_id,
                status=HITLStatus.APPROVED,
                scale_factor=1.0,
                decided_by="AUTO_MOCK",
            )

        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self.pending_futures[proposal.proposal_id] = future

        keyboard = [
            [
                InlineKeyboardButton("✅ APPROVE", callback_data=f"app_{proposal.proposal_id}"),
                InlineKeyboardButton("⚡ HALF", callback_data=f"hlf_{proposal.proposal_id}"),
                InlineKeyboardButton("❌ REJECT", callback_data=f"rej_{proposal.proposal_id}"),
            ]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        message_text = self.format_proposal_message(proposal, decision)
        sent_msg = None

        try:
            sent_msg = await self.app.bot.send_message(
                chat_id=self.chat_id,
                text=message_text,
                parse_mode="HTML",
                reply_markup=reply_markup,
            )

            # Wait for authorized user button press with timeout
            result: HITLDecision = await asyncio.wait_for(future, timeout=self.timeout_seconds)

            # Live post-approval price drift guard (fails closed if fetcher fails)
            if result.status in (HITLStatus.APPROVED, HITLStatus.HALF_SIZE):
                live_price = await self._resolve_post_approval_price(
                    fallback_price=current_market_price,
                    price_fetcher=price_fetcher,
                )
                if live_price is None:
                    logger.warning(
                        "Unable to fetch live post-approval price; failing closed for proposal %s",
                        proposal.proposal_id,
                    )
                    await self._safe_edit_message(
                        sent_msg,
                        message_text + "\n\n⚠️ <b>ABORTED: Live price unavailable for drift check.</b>",
                    )
                    return HITLDecision(
                        proposal_id=proposal.proposal_id,
                        status=HITLStatus.PRICE_DRIFT_ABORT,
                        scale_factor=0.0,
                        decided_by="PRICE_DRIFT_GUARD_NO_PRICE",
                    )

                drift = (
                    abs(live_price - proposal.entry_target_price) / proposal.entry_target_price
                    if proposal.entry_target_price > 0
                    else 0.0
                )
                if drift > self.max_slippage_pct:
                    logger.warning(
                        "Price drifted %.2f%% (entry=%.2f, live=%.2f) > limit %.2f%%; aborting proposal %s",
                        drift * 100,
                        proposal.entry_target_price,
                        live_price,
                        self.max_slippage_pct * 100,
                        proposal.proposal_id,
                    )
                    await self._safe_edit_message(
                        sent_msg,
                        message_text + f"\n\n⚠️ <b>ABORTED: Price drifted {drift:.2%} during approval window.</b>",
                    )
                    return HITLDecision(
                        proposal_id=proposal.proposal_id,
                        status=HITLStatus.PRICE_DRIFT_ABORT,
                        scale_factor=0.0,
                        decided_by="PRICE_DRIFT_GUARD",
                    )

            status_text = (
                "✅ <b>APPROVED</b>"
                if result.status == HITLStatus.APPROVED
                else ("⚡ <b>HALF SIZE APPROVED</b>" if result.status == HITLStatus.HALF_SIZE else "❌ <b>REJECTED</b>")
            )
            await self._safe_edit_message(sent_msg, message_text + f"\n\nStatus: {status_text}")
            return result

        except asyncio.TimeoutError:
            logger.warning("Proposal %s timed out after %ss", proposal.proposal_id, self.timeout_seconds)
            await self._safe_edit_message(
                sent_msg,
                message_text + "\n\n⏱ <b>EXPIRED: Auto-rejected due to timeout.</b>",
            )
            return HITLDecision(
                proposal_id=proposal.proposal_id,
                status=HITLStatus.TIMED_OUT,
                scale_factor=0.0,
                decided_by="TIMEOUT",
            )
        finally:
            self.pending_futures.pop(proposal.proposal_id, None)

    async def _handle_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Handle inline button callbacks after verifying sender authorization."""
        query = update.callback_query
        if query is None:
            return

        if not self._is_authorized_callback(update):
            sender_id = getattr(getattr(query, "from_user", None), "id", "unknown")
            logger.warning("Rejected unauthorized Telegram HITL callback from user_id=%s", sender_id)
            await query.answer("Unauthorized user.", show_alert=True)
            return

        await query.answer()

        data = query.data
        if not data or len(data) < 5:
            return

        action, proposal_id = data[:3], data[4:]
        future = self.pending_futures.get(proposal_id)
        if not future or future.done():
            return

        user_id = getattr(getattr(query, "from_user", None), "id", None)

        if action == "app":
            future.set_result(HITLDecision(
                proposal_id=proposal_id,
                status=HITLStatus.APPROVED,
                scale_factor=1.0,
                decided_by="USER",
                user_id=user_id,
            ))
        elif action == "hlf":
            future.set_result(HITLDecision(
                proposal_id=proposal_id,
                status=HITLStatus.HALF_SIZE,
                scale_factor=0.5,
                decided_by="USER",
                user_id=user_id,
            ))
        elif action == "rej":
            future.set_result(HITLDecision(
                proposal_id=proposal_id,
                status=HITLStatus.REJECTED,
                scale_factor=0.0,
                decided_by="USER",
                user_id=user_id,
            ))

    async def _handle_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """List available authorized bot commands and current operating mode."""
        if not self._authorize_command(update, "help"):
            return
        try:
            mode = "unknown"
            if self.status_provider is not None:
                status = await self._invoke_callback(self.status_provider)
                if isinstance(status, dict):
                    mode = str(status.get("mode", "unknown"))
            safe_mode = html.escape(mode)
            text = (
                f"🤖 <b>ThinkTank Trading Bot Commands</b>\n"
                f"Operating mode: <code>{safe_mode}</code>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"/help — List available commands\n"
                f"/status — System &amp; agent health summary\n"
                f"/positions — Open positions and unrealized P&amp;L\n"
                f"/risk — Equity, drawdowns, locked capital &amp; circuit breakers\n"
                f"/pause — Pause accepting new trade alerts\n"
                f"/resume — Resume accepting new trade alerts\n"
                f"/kill — Activate emergency kill switch (creates lockfile)"
            )
            await self._safe_reply(update, text)
        except Exception as exc:
            logger.exception("Error handling /help command: %s", exc)
            await self._safe_reply(update, "⚠️ Error generating help. Check bot logs for details.")

    async def _handle_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Report current system status from the injected status_provider."""
        if not self._authorize_command(update, "status"):
            return
        if self.status_provider is None:
            await self._safe_reply(update, "ℹ️ Status provider not configured.")
            return
        try:
            status = await self._invoke_callback(self.status_provider) or {}
            mode = html.escape(str(status.get("mode", "unknown")))
            halted = bool(status.get("trading_halted", False))
            lockfile_exists = bool(status.get("lockfile_exists", False))
            paused = bool(status.get("paused", False))
            active_positions = int(status.get("active_positions_count", 0))
            pending_proposals = int(status.get("pending_proposals_count", len(self.pending_futures)))
            hmm_trained = bool(status.get("hmm_trained", False))
            alpaca_connected = bool(status.get("alpaca_connected", False))

            halt_label = "YES (lockfile)" if lockfile_exists else ("YES" if halted else "NO")
            text = (
                f"📊 <b>System Status</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"• <b>Mode</b>: <code>{mode}</code>\n"
                f"• <b>Trading Halted</b>: <code>{html.escape(halt_label)}</code>\n"
                f"• <b>Alerts Paused</b>: <code>{'YES' if paused else 'NO'}</code>\n"
                f"• <b>Active Positions</b>: <code>{active_positions}</code>\n"
                f"• <b>Pending HITL Proposals</b>: <code>{pending_proposals}</code>\n"
                f"• <b>HMM Trained</b>: <code>{'YES' if hmm_trained else 'NO'}</code>\n"
                f"• <b>Alpaca Connected</b>: <code>{'YES' if alpaca_connected else 'NO'}</code>"
            )
            await self._safe_reply(update, text)
        except Exception as exc:
            logger.exception("Error handling /status command: %s", exc)
            await self._safe_reply(update, "⚠️ Error reading status. Check bot logs for details.")

    async def _handle_positions(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """List open positions from the injected positions_provider."""
        if not self._authorize_command(update, "positions"):
            return
        if self.positions_provider is None:
            await self._safe_reply(update, "ℹ️ Positions provider not configured.")
            return
        try:
            positions = await self._invoke_callback(self.positions_provider) or []
            if not positions:
                await self._safe_reply(update, "📭 <b>Open Positions</b>\nNo open positions.")
                return

            lines = [
                f"📈 <b>Open Positions ({len(positions)})</b>",
                "━━━━━━━━━━━━━━━━━━━━━━━━━",
            ]
            for pos in positions:
                symbol = html.escape(str(pos.get("symbol", "?")))
                side = html.escape(str(pos.get("side", "?")))
                shares = int(pos.get("shares", 0))
                entry = float(pos.get("avg_entry_price", 0.0))
                current = float(pos.get("current_price", 0.0))
                pnl = float(pos.get("unrealized_pnl", 0.0))
                pnl_pct = float(pos.get("unrealized_pnl_pct", 0.0))
                lines.append(
                    f"• <b>{symbol}</b> ({side} <code>{shares}</code>): "
                    f"Entry <code>${entry:,.2f}</code> | Now <code>${current:,.2f}</code> | "
                    f"P&amp;L <code>${pnl:+,.2f}</code> (<code>{pnl_pct:+.2%}</code>)"
                )
            await self._safe_reply(update, "\n".join(lines))
        except Exception as exc:
            logger.exception("Error handling /positions command: %s", exc)
            await self._safe_reply(update, "⚠️ Error reading positions. Check bot logs for details.")

    async def _handle_risk(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Report equity, drawdowns, locked HITL capital, and circuit breaker state."""
        if not self._authorize_command(update, "risk"):
            return
        if self.risk_provider is None:
            await self._safe_reply(update, "ℹ️ Risk provider not configured.")
            return
        try:
            risk = await self._invoke_callback(self.risk_provider) or {}
            equity = float(risk.get("current_equity", 0.0))
            cash = float(risk.get("cash", 0.0))
            daily_dd = float(risk.get("daily_drawdown", 0.0))
            peak_dd = float(risk.get("peak_drawdown", 0.0))
            locked_cap = float(risk.get("pending_hitl_capital", 0.0))
            cb_active = bool(risk.get("circuit_breaker_active", False))
            halt_trading = bool(risk.get("halt_trading", False))
            lockfile_exists = bool(risk.get("lockfile_exists", False))
            lockfile_path = html.escape(str(risk.get("lockfile_path", "trading_halted.lock")))
            reason = html.escape(str(risk.get("reason", "N/A")))

            cb_status = "HALTED" if halt_trading else ("REDUCE_SIZE" if cb_active else "OK")
            lock_status = f"PRESENT ({lockfile_path})" if lockfile_exists else "Absent"

            text = (
                f"🛡️ <b>Risk &amp; Capital Summary</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"• <b>Equity</b>: <code>${equity:,.2f}</code>\n"
                f"• <b>Cash</b>: <code>${cash:,.2f}</code>\n"
                f"• <b>Daily Drawdown</b>: <code>{daily_dd:.2%}</code>\n"
                f"• <b>Peak Drawdown</b>: <code>{peak_dd:.2%}</code>\n"
                f"• <b>Pending HITL Locked</b>: <code>${locked_cap:,.2f}</code>\n"
                f"• <b>Circuit Breaker</b>: <code>{cb_status}</code>\n"
                f"• <b>Lockfile</b>: <code>{lock_status}</code>\n"
                f"• <b>Detail</b>: {reason}"
            )
            await self._safe_reply(update, text)
        except Exception as exc:
            logger.exception("Error handling /risk command: %s", exc)
            await self._safe_reply(update, "⚠️ Error reading risk metrics. Check bot logs for details.")

    async def _handle_pause(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Pause acceptance of new trade alerts without stopping exits or monitoring."""
        if not self._authorize_command(update, "pause"):
            return
        if self.on_pause is None:
            await self._safe_reply(update, "ℹ️ Pause handler not configured.")
            return
        try:
            await self._invoke_callback(self.on_pause)
            await self._safe_reply(
                update,
                "⏸ <b>New Trade Alerts Paused</b>\n"
                "Incoming trade alerts will be suppressed. Existing position monitoring remains active.\n"
                "Send /resume to accept new alerts again.",
            )
        except Exception as exc:
            logger.exception("Error handling /pause command: %s", exc)
            await self._safe_reply(update, "⚠️ Error pausing trading. Check bot logs for details.")

    async def _handle_resume(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Resume accepting new trade alerts without silently deleting the emergency lockfile."""
        if not self._authorize_command(update, "resume"):
            return
        if self.on_resume is None:
            await self._safe_reply(update, "ℹ️ Resume handler not configured.")
            return
        try:
            result = await self._invoke_callback(self.on_resume)
            lockfile_exists = bool(result.get("lockfile_exists", False)) if isinstance(result, dict) else False
            lockfile_path = html.escape(str((result or {}).get("lockfile_path", "trading_halted.lock"))) if isinstance(result, dict) else "trading_halted.lock"
            if lockfile_exists:
                await self._safe_reply(
                    update,
                    f"⚠️ <b>Alerts Unpaused — Emergency Lockfile Still Active</b>\n"
                    f"The physical lockfile <code>{lockfile_path}</code> was <b>NOT</b> deleted.\n"
                    f"New trades remain halted until you manually delete the lockfile on the host.",
                )
            else:
                await self._safe_reply(
                    update,
                    "▶️ <b>Trading Alerts Resumed</b>\n"
                    "Bot is now accepting new TradingView alerts.",
                )
        except Exception as exc:
            logger.exception("Error handling /resume command: %s", exc)
            await self._safe_reply(update, "⚠️ Error resuming trading. Check bot logs for details.")

    def cancel_pending_proposals(self, decided_by: str = "KILL_SWITCH") -> int:
        """Reject all in-flight HITL approval futures immediately (e.g. on /kill)."""
        cancelled = 0
        for proposal_id, future in list(self.pending_futures.items()):
            if not future.done():
                future.set_result(
                    HITLDecision(
                        proposal_id=proposal_id,
                        status=HITLStatus.REJECTED,
                        scale_factor=0.0,
                        decided_by=decided_by,
                    )
                )
                cancelled += 1
        if cancelled:
            logger.warning("Cancelled %d pending HITL proposal(s) due to %s", cancelled, decided_by)
        return cancelled

    async def _handle_kill(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Activate emergency kill switch, pause alerts, and cancel pending proposals."""
        if not self._authorize_command(update, "kill"):
            return
        if self.on_kill is None:
            await self._safe_reply(update, "ℹ️ Kill switch handler not configured.")
            return
        try:
            # Immediately reject any pending HITL approval requests before disk I/O
            cancelled_count = self.cancel_pending_proposals(decided_by="KILL_SWITCH")
            result = await self._invoke_callback(self.on_kill)
            if isinstance(result, dict) and result.get("ok") is False:
                await self._safe_reply(
                    update,
                    f"⚠️ <b>Kill Switch Partial Failure</b>\n"
                    f"• Alerts paused in memory &amp; <code>{cancelled_count}</code> pending proposal(s) cancelled.\n"
                    f"• Failed to persist physical lockfile — check host logs immediately.",
                )
                return

            lockfile_path = (
                html.escape(str(result.get("lockfile_path", "trading_halted.lock")))
                if isinstance(result, dict)
                else "trading_halted.lock"
            )
            await self._safe_reply(
                update,
                f"🛑 <b>EMERGENCY KILL SWITCH ACTIVATED</b>\n"
                f"• Lockfile created: <code>{lockfile_path}</code>\n"
                f"• Cancelled <code>{cancelled_count}</code> pending HITL proposal(s).\n"
                f"• New trade alerts are halted and paused.\n"
                f"• Manual deletion of the lockfile is required to resume trading.",
            )
        except Exception as exc:
            logger.exception("Error handling /kill command: %s", exc)
            await self._safe_reply(update, "⚠️ Error activating kill switch. Check bot logs for details.")

    async def shutdown(self) -> None:
        """Gracefully stop updater and bot even if startup partially failed."""
        app = self.app
        if app is None:
            self._is_running = False
            return

        try:
            updater = getattr(app, "updater", None)
            if updater is not None and getattr(updater, "running", False):
                await updater.stop()
        except Exception as exc:
            logger.warning("Error stopping Telegram updater: %s", exc)
        finally:
            try:
                if getattr(app, "running", False):
                    await app.stop()
            except Exception as exc:
                logger.warning("Error stopping Telegram app: %s", exc)
            finally:
                try:
                    await app.shutdown()
                except Exception as exc:
                    logger.warning("Error shutting down Telegram app: %s", exc)
                finally:
                    self._is_running = False
                    self.app = None
