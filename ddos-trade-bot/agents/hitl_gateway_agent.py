"""HITL Gateway Agent.

Integrates TelegramHITLGateway with the multi-agent pipeline.
Enforces require_confirmation_for_paper / require_confirmation_for_live policies,
disallows silent auto-mock in live mode, and forwards live price_fetcher callbacks.
"""

import os
from typing import Any, Dict, Optional

from agents.base_agent import BaseAgent
from hitl.telegram_bot import TelegramHITLGateway
from core.state_models import TradeProposal, RiskDecision, HITLDecision, HITLStatus


def _parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "no", "")
    return bool(value)


class HITLGatewayAgent(BaseAgent):
    """Manages trader approval gateway."""

    def __init__(self, config: Dict[str, Any] = None, mode: str = "paper"):
        super().__init__(name="HITLGatewayAgent", config=config)
        self.mode = mode.lower()

        hitl_cfg = self.config.get("hitl") or {}
        timeout_seconds = int(hitl_cfg.get("approval_timeout_seconds", 300))
        max_slippage = float(hitl_cfg.get("max_slippage_pct", 0.003))
        poll_interval = float((hitl_cfg.get("telegram") or {}).get("poll_interval_seconds", 2.0))
        self.require_confirmation_for_paper = _parse_bool(
            hitl_cfg.get("require_confirmation_for_paper", False), default=False
        )
        # Always require manual confirmation in live trading mode
        self.require_confirmation_for_live = True

        bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "")
        chat_id = os.getenv("TELEGRAM_CHAT_ID", "")

        self.gateway = TelegramHITLGateway(
            bot_token=bot_token,
            chat_id=chat_id,
            timeout_seconds=timeout_seconds,
            max_slippage_pct=max_slippage,
            allow_auto_mock=(self.mode != "live"),
            poll_interval_seconds=poll_interval,
        )

    def requires_confirmation(self, force_hitl: bool = False) -> bool:
        """Determine whether the current proposal requires interactive HITL approval."""
        if force_hitl or self.mode == "live":
            return True
        return self.require_confirmation_for_paper

    async def initialize(self) -> None:
        """Start async Telegram polling."""
        await self.gateway.initialize()

    async def notify(self, text: str) -> bool:
        """Send a proactive HTML notification via the Telegram gateway."""
        return await self.gateway.send_notification(text)

    async def process(self, context: Dict[str, Any]) -> Optional[HITLDecision]:
        """Dispatch approval request to Telegram or auto-approve per mode policy."""
        proposal: TradeProposal = context.get("proposal")
        decision: RiskDecision = context.get("risk_decision")
        raw_price = context.get("current_price")
        current_market_price = float(
            raw_price if raw_price is not None else (proposal.entry_target_price if proposal else 0.0)
        )
        price_fetcher = context.get("price_fetcher")
        force_hitl = bool(context.get("force_hitl", False))

        if not proposal or not decision or not decision.approved:
            return None

        if not self.requires_confirmation(force_hitl=force_hitl):
            self.logger.info(
                "Paper mode auto-approval enabled (require_confirmation_for_paper=false); "
                "approving %s without Telegram prompt.",
                proposal.symbol,
            )
            return HITLDecision(
                proposal_id=proposal.proposal_id,
                status=HITLStatus.APPROVED,
                scale_factor=1.0,
                decided_by="PAPER_AUTO",
            )

        hitl_decision = await self.gateway.request_approval(
            proposal=proposal,
            decision=decision,
            current_market_price=current_market_price,
            price_fetcher=price_fetcher,
        )

        self.logger.info(
            "HITL Decision for %s: status=%s, scale_factor=%s, by=%s",
            proposal.symbol,
            hitl_decision.status.value,
            hitl_decision.scale_factor,
            hitl_decision.decided_by,
        )
        return hitl_decision
