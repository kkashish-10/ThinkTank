"""Telegram Human-in-the-Loop (HITL) Interactive Gateway.

Provides async mobile approval with inline keyboard buttons,
sender authorization, 300-second auto-expiration timeout, and
live post-approval 0.3% price-drift protection.
"""

import asyncio
import inspect
import logging
from typing import Awaitable, Callable, Dict, Optional, Union

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, ContextTypes

from core.state_models import TradeProposal, RiskDecision, HITLDecision, HITLStatus

logger = logging.getLogger(__name__)

PriceFetcher = Callable[[], Union[Optional[float], Awaitable[Optional[float]]]]


def _is_placeholder(value: str) -> bool:
    cleaned = (value or "").strip().lower()
    return (not cleaned) or cleaned.startswith("your_") or cleaned.endswith("_here")


class TelegramHITLGateway:
    """Manages mobile trade authorizations via Telegram Bot API."""

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        timeout_seconds: int = 300,
        max_slippage_pct: float = 0.003,
        allow_auto_mock: bool = True,
    ):
        self.bot_token = (bot_token or "").strip()
        self.chat_id = str(chat_id or "").strip()
        self.timeout_seconds = timeout_seconds
        self.max_slippage_pct = max_slippage_pct
        self.allow_auto_mock = allow_auto_mock

        self.app: Optional[Application] = None
        self.pending_futures: Dict[str, asyncio.Future] = {}
        self.proposals: Dict[str, TradeProposal] = {}
        self._is_running = False

    async def initialize(self) -> None:
        """Initialize the Telegram application and handlers."""
        if _is_placeholder(self.bot_token) or _is_placeholder(self.chat_id):
            if not self.allow_auto_mock:
                raise RuntimeError(
                    "Telegram HITL credentials (TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID) are required "
                    "when auto-mock is disabled (e.g. live trading mode)."
                )
            logger.warning("Telegram bot credentials not configured; HITL gateway running in mock/auto mode")
            return

        self.app = Application.builder().token(self.bot_token).build()
        self.app.add_handler(CallbackQueryHandler(self._handle_callback))
        await self.app.initialize()
        await self.app.start()
        # Start long polling in background
        asyncio.create_task(self.app.updater.start_polling(poll_interval=2.0))
        self._is_running = True
        logger.info("Telegram HITL Gateway initialized and polling for callbacks.")

    def format_proposal_message(self, proposal: TradeProposal, decision: RiskDecision) -> str:
        """Build Markdown-formatted proposal card."""
        action_emoji = "🟢" if proposal.side.value == "BUY" else "🔴"
        notional = decision.approved_shares * proposal.entry_target_price

        text = (
            f"🚨 *TRADE PROPOSAL: {proposal.side.value} {proposal.symbol}* {action_emoji}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• *Thesis*: {proposal.thesis_summary}\n"
            f"• *Entry Target*: `${proposal.entry_target_price:,.2f}`\n"
            f"• *Stop Loss*: `${decision.stop_loss_required:,.2f}`\n"
            f"• *Take Profit*: `${proposal.take_profit_price:,.2f}`\n"
            f"• *Approved Shares*: `{decision.approved_shares}` (`${notional:,.2f}`)\n"
            f"• *Account Risk*: `${decision.risk_dollars:,.2f}` (`{decision.risk_pct_equity:.2%}` equity)\n"
            f"• *Risk Clearance*: *PASSED*\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"⏱ _Auto-expires in {self.timeout_seconds} seconds_"
        )
        return text

    async def _resolve_post_approval_price(
        self,
        fallback_price: float,
        price_fetcher: Optional[PriceFetcher],
    ) -> float:
        """Fetch live price after user confirmation for accurate slippage/drift check."""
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
        return fallback_price

    def _is_authorized_callback(self, update: Update) -> bool:
        """Verify callback originated from the configured chat/user ID."""
        if not self.chat_id:
            return False
        query = update.callback_query
        if query is None:
            return False

        # Group chats use negative numeric IDs; match message chat_id in that case.
        if self.chat_id.startswith("-"):
            msg = getattr(query, "message", None)
            msg_chat_id = str(getattr(msg, "chat_id", "")) if msg is not None else ""
            return msg_chat_id == self.chat_id

        user = getattr(query, "from_user", None)
        user_id = str(getattr(user, "id", "")) if user is not None else ""
        return user_id == self.chat_id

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
        self.proposals[proposal.proposal_id] = proposal

        keyboard = [
            [
                InlineKeyboardButton("✅ APPROVE", callback_data=f"app_{proposal.proposal_id}"),
                InlineKeyboardButton("⚡ HALF", callback_data=f"hlf_{proposal.proposal_id}"),
                InlineKeyboardButton("❌ REJECT", callback_data=f"rej_{proposal.proposal_id}"),
            ]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)

        message_text = self.format_proposal_message(proposal, decision)
        sent_msg = await self.app.bot.send_message(
            chat_id=self.chat_id,
            text=message_text,
            parse_mode="Markdown",
            reply_markup=reply_markup,
        )

        try:
            # Wait for authorized user button press with timeout
            result: HITLDecision = await asyncio.wait_for(future, timeout=self.timeout_seconds)

            # Live post-approval price drift guard
            if result.status in (HITLStatus.APPROVED, HITLStatus.HALF_SIZE):
                live_price = await self._resolve_post_approval_price(
                    fallback_price=current_market_price,
                    price_fetcher=price_fetcher,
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
                    await sent_msg.edit_text(
                        message_text + f"\n\n⚠️ *ABORTED: Price drifted {drift:.2%} during approval window.*",
                        parse_mode="Markdown",
                    )
                    return HITLDecision(
                        proposal_id=proposal.proposal_id,
                        status=HITLStatus.PRICE_DRIFT_ABORT,
                        scale_factor=0.0,
                        decided_by="PRICE_DRIFT_GUARD",
                    )

            status_text = (
                "✅ *APPROVED*"
                if result.status == HITLStatus.APPROVED
                else ("⚡ *HALF SIZE APPROVED*" if result.status == HITLStatus.HALF_SIZE else "❌ *REJECTED*")
            )
            await sent_msg.edit_text(message_text + f"\n\nStatus: {status_text}", parse_mode="Markdown")
            return result

        except asyncio.TimeoutError:
            logger.warning("Proposal %s timed out after %ss", proposal.proposal_id, self.timeout_seconds)
            await sent_msg.edit_text(
                message_text + "\n\n⏱ *EXPIRED: Auto-rejected due to timeout.*",
                parse_mode="Markdown",
            )
            return HITLDecision(
                proposal_id=proposal.proposal_id,
                status=HITLStatus.TIMED_OUT,
                scale_factor=0.0,
                decided_by="TIMEOUT",
            )
        finally:
            self.pending_futures.pop(proposal.proposal_id, None)
            self.proposals.pop(proposal.proposal_id, None)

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

        if action == "app":
            future.set_result(HITLDecision(
                proposal_id=proposal_id,
                status=HITLStatus.APPROVED,
                scale_factor=1.0,
                decided_by="USER",
                user_id=query.from_user.id,
            ))
        elif action == "hlf":
            future.set_result(HITLDecision(
                proposal_id=proposal_id,
                status=HITLStatus.HALF_SIZE,
                scale_factor=0.5,
                decided_by="USER",
                user_id=query.from_user.id,
            ))
        elif action == "rej":
            future.set_result(HITLDecision(
                proposal_id=proposal_id,
                status=HITLStatus.REJECTED,
                scale_factor=0.0,
                decided_by="USER",
                user_id=query.from_user.id,
            ))

    async def shutdown(self) -> None:
        """Gracefully stop updater and bot."""
        if self.app and self._is_running:
            await self.app.updater.stop()
            await self.app.stop()
            await self.app.shutdown()
            self._is_running = False
