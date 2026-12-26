"""Unit tests for TelegramHITLGateway commands, authorization, notifications, and HITL flows."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.state_models import (
    HITLStatus,
    MacroSentimentState,
    MarketRegimeState,
    OrderSide,
    RegimeType,
    RiskDecision,
    TechnicalSignal,
    TradeProposal,
)
from hitl.telegram_bot import TelegramHITLGateway


def _make_proposal(
    symbol: str = "SPY",
    side: OrderSide = OrderSide.BUY,
    entry_price: float = 500.0,
    thesis: str = "Bullish breakout",
) -> TradeProposal:
    regime = MarketRegimeState(
        regime_id=0,
        regime_label=RegimeType.BULL_CALM,
        confidence=0.85,
    )
    macro = MacroSentimentState()
    tech = TechnicalSignal(
        symbol=symbol,
        direction=side,
        conviction=0.8,
        current_price=entry_price,
        suggested_stop_loss=entry_price * 0.99,
        suggested_take_profit=entry_price * 1.02,
    )
    return TradeProposal(
        symbol=symbol,
        side=side,
        allocation_pct=0.10,
        target_shares=10,
        notional_value=entry_price * 10,
        entry_target_price=entry_price,
        stop_loss_price=entry_price * 0.99,
        take_profit_price=entry_price * 1.02,
        thesis_summary=thesis,
        regime=regime,
        macro=macro,
        technical=tech,
    )


def _make_risk_decision(proposal: TradeProposal) -> RiskDecision:
    return RiskDecision(
        proposal_id=proposal.proposal_id,
        approved=True,
        original_shares=proposal.target_shares,
        approved_shares=proposal.target_shares,
        stop_loss_required=proposal.stop_loss_price,
        risk_dollars=50.0,
        risk_pct_equity=0.0005,
    )


def _make_message_update(user_id=12345, chat_id=12345, has_user=True):
    reply_text = AsyncMock()
    from_user = SimpleNamespace(id=user_id) if has_user else None
    message = SimpleNamespace(
        from_user=from_user,
        chat_id=chat_id,
        reply_text=reply_text,
    )
    return SimpleNamespace(message=message), reply_text


def _make_callback_update(data: str, user_id=12345, chat_id=12345, has_user=True):
    answer = AsyncMock()
    from_user = SimpleNamespace(id=user_id) if has_user else None
    message = SimpleNamespace(chat_id=chat_id)
    query = SimpleNamespace(
        data=data,
        from_user=from_user,
        message=message,
        answer=answer,
    )
    return SimpleNamespace(callback_query=query), answer


def _make_running_gateway(chat_id: str = "12345", **kwargs) -> TelegramHITLGateway:
    gw = TelegramHITLGateway(
        bot_token="123456:TEST_TOKEN",
        chat_id=chat_id,
        **kwargs,
    )
    sent_msg = SimpleNamespace(edit_text=AsyncMock())
    bot = SimpleNamespace(send_message=AsyncMock(return_value=sent_msg))
    gw.app = SimpleNamespace(bot=bot)
    gw._is_running = True
    return gw


# ---------------------------------------------------------------------------
# Authorization tests
# ---------------------------------------------------------------------------


def test_callback_authorization_dm_and_group():
    dm_gw = TelegramHITLGateway(bot_token="tok", chat_id="12345")

    ok_update, _ = _make_callback_update("app_p1", user_id=12345, chat_id=12345)
    assert dm_gw._is_authorized_callback(ok_update) is True

    bad_user, _ = _make_callback_update("app_p1", user_id=99999, chat_id=12345)
    assert dm_gw._is_authorized_callback(bad_user) is False

    dm_user_in_group, _ = _make_callback_update("app_p1", user_id=12345, chat_id=-100555666)
    assert dm_gw._is_authorized_callback(dm_user_in_group) is False

    no_user, _ = _make_callback_update("app_p1", has_user=False)
    assert dm_gw._is_authorized_callback(no_user) is False

    group_gw = TelegramHITLGateway(bot_token="tok", chat_id="-100777888")
    ok_group, _ = _make_callback_update("app_p1", user_id=42, chat_id=-100777888)
    assert group_gw._is_authorized_callback(ok_group) is True

    bad_group, _ = _make_callback_update("app_p1", user_id=42, chat_id=-100111222)
    assert group_gw._is_authorized_callback(bad_group) is False

    empty_gw = TelegramHITLGateway(bot_token="tok", chat_id="")
    assert empty_gw._is_authorized_callback(ok_update) is False


def test_command_authorization_blocks_unauthorized_senders():
    status_cb = MagicMock(return_value={"mode": "paper"})
    positions_cb = MagicMock(return_value=[{"symbol": "SECRET", "side": "BUY", "shares": 10}])
    risk_cb = MagicMock(return_value={"current_equity": 999999.0})
    pause_cb = MagicMock(return_value={"paused": True})
    resume_cb = MagicMock(return_value={"paused": False})
    kill_cb = MagicMock(return_value={"ok": True, "lockfile_path": "trading_halted.lock"})

    gw = _make_running_gateway(
        chat_id="12345",
        status_provider=status_cb,
        positions_provider=positions_cb,
        risk_provider=risk_cb,
        on_pause=pause_cb,
        on_resume=resume_cb,
        on_kill=kill_cb,
    )

    unauth_update, reply_mock = _make_message_update(user_id=54321, chat_id=54321)
    no_user_update, no_user_reply = _make_message_update(has_user=False)
    handlers = [
        gw._handle_help,
        gw._handle_status,
        gw._handle_positions,
        gw._handle_risk,
        gw._handle_pause,
        gw._handle_resume,
        gw._handle_kill,
    ]

    async def _run():
        for handler in handlers:
            await handler(unauth_update, None)
            await handler(no_user_update, None)

    asyncio.run(_run())

    reply_mock.assert_not_awaited()
    no_user_reply.assert_not_awaited()
    status_cb.assert_not_called()
    positions_cb.assert_not_called()
    risk_cb.assert_not_called()
    pause_cb.assert_not_called()
    resume_cb.assert_not_called()
    kill_cb.assert_not_called()


def test_command_authorization_group_chat():
    gw = _make_running_gateway(
        chat_id="-100999888",
        status_provider=lambda: {
            "mode": "paper",
            "trading_halted": False,
            "paused": False,
            "active_positions_count": 1,
            "pending_proposals_count": 0,
            "hmm_trained": True,
            "alpaca_connected": True,
        },
    )

    ok_update, ok_reply = _make_message_update(user_id=777, chat_id=-100999888)
    bad_update, bad_reply = _make_message_update(user_id=777, chat_id=-100111222)

    async def _run():
        await gw._handle_status(ok_update, None)
        await gw._handle_status(bad_update, None)

    asyncio.run(_run())

    ok_reply.assert_awaited_once()
    bad_reply.assert_not_awaited()


# ---------------------------------------------------------------------------
# Command outputs & HTML escaping
# ---------------------------------------------------------------------------


def test_command_outputs_escape_html():
    gw = _make_running_gateway(
        chat_id="12345",
        status_provider=lambda: {
            "mode": "paper<script>&\"'",
            "trading_halted": False,
            "lockfile_exists": False,
            "paused": True,
            "active_positions_count": 2,
            "pending_proposals_count": 1,
            "hmm_trained": True,
            "alpaca_connected": False,
        },
        positions_provider=lambda: [
            {
                "symbol": "A<b>C&D",
                "side": "BUY<x>",
                "shares": 15,
                "avg_entry_price": 100.0,
                "current_price": 105.5,
                "unrealized_pnl": 82.5,
                "unrealized_pnl_pct": 0.055,
            }
        ],
        risk_provider=lambda: {
            "current_equity": 100000.0,
            "cash": 85000.0,
            "daily_drawdown": 0.0123,
            "peak_drawdown": 0.025,
            "pending_hitl_capital": 5000.0,
            "circuit_breaker_active": False,
            "halt_trading": False,
            "lockfile_exists": True,
            "lockfile_path": "/tmp/<lock>&.lock",
            "reason": "Alert <tag> & detail",
        },
    )

    update_help, reply_help = _make_message_update()
    update_status, reply_status = _make_message_update()
    update_pos, reply_pos = _make_message_update()
    update_risk, reply_risk = _make_message_update()

    async def _run():
        await gw._handle_help(update_help, None)
        await gw._handle_status(update_status, None)
        await gw._handle_positions(update_pos, None)
        await gw._handle_risk(update_risk, None)

    asyncio.run(_run())

    help_text = reply_help.call_args.args[0]
    assert reply_help.call_args.kwargs["parse_mode"] == "HTML"
    assert "paper&lt;script&gt;&amp;" in help_text
    assert "<script>" not in help_text

    status_text = reply_status.call_args.args[0]
    assert reply_status.call_args.kwargs["parse_mode"] == "HTML"
    assert "paper&lt;script&gt;&amp;" in status_text
    assert "<b>Alerts Paused</b>: <code>YES</code>" in status_text

    pos_text = reply_pos.call_args.args[0]
    assert reply_pos.call_args.kwargs["parse_mode"] == "HTML"
    assert "A&lt;b&gt;C&amp;D" in pos_text
    assert "BUY&lt;x&gt;" in pos_text
    assert "<b>C&D" not in pos_text

    risk_text = reply_risk.call_args.args[0]
    assert reply_risk.call_args.kwargs["parse_mode"] == "HTML"
    assert "/tmp/&lt;lock&gt;&amp;.lock" in risk_text
    assert "Alert &lt;tag&gt; &amp; detail" in risk_text
    assert "<tag>" not in risk_text

    proposal = _make_proposal(symbol="SPY<x>", thesis="Test <b>& thesis")
    decision = _make_risk_decision(proposal)
    card = gw.format_proposal_message(proposal, decision)
    assert "SPY&lt;x&gt;" in card
    assert "Test &lt;b&gt;&amp; thesis" in card


# ---------------------------------------------------------------------------
# Pause / Resume / Kill behavior & lockfile safety
# ---------------------------------------------------------------------------


def test_pause_resume_and_kill_lockfile_behavior(tmp_path: Path):
    lockfile = tmp_path / "trading_halted.lock"
    state = {"paused": False}

    def on_pause():
        state["paused"] = True
        return {"paused": True, "lockfile_exists": lockfile.exists()}

    def on_resume():
        state["paused"] = False
        return {
            "paused": False,
            "lockfile_exists": lockfile.exists(),
            "lockfile_path": str(lockfile),
        }

    def on_kill():
        lockfile.write_text("HALTED: test kill switch\n")
        state["paused"] = True
        return {"ok": True, "halted": True, "paused": True, "lockfile_path": str(lockfile)}

    gw = _make_running_gateway(
        on_pause=on_pause,
        on_resume=on_resume,
        on_kill=on_kill,
    )

    u_pause, r_pause = _make_message_update()
    u_resume_ok, r_resume_ok = _make_message_update()
    u_kill, r_kill = _make_message_update()
    u_resume_locked, r_resume_locked = _make_message_update()

    async def _run():
        await gw._handle_pause(u_pause, None)
        assert state["paused"] is True

        await gw._handle_resume(u_resume_ok, None)
        assert state["paused"] is False

        await gw._handle_kill(u_kill, None)
        assert lockfile.exists() is True
        assert state["paused"] is True

        await gw._handle_resume(u_resume_locked, None)

    asyncio.run(_run())

    assert "Paused" in r_pause.call_args.args[0]
    assert "Resumed" in r_resume_ok.call_args.args[0]
    assert "KILL SWITCH ACTIVATED" in r_kill.call_args.args[0]
    # /resume must NOT silently delete the physical emergency lockfile
    assert lockfile.exists() is True
    assert "NOT" in r_resume_locked.call_args.args[0]
    assert "Lockfile Still Active" in r_resume_locked.call_args.args[0]


# ---------------------------------------------------------------------------
# Proactive notifications
# ---------------------------------------------------------------------------


def test_send_notification_configured_failing_and_unconfigured():
    gw = _make_running_gateway(chat_id="12345")

    async def _run_ok():
        return await gw.send_notification("<b>Hello</b>")

    assert asyncio.run(_run_ok()) is True
    gw.app.bot.send_message.assert_awaited_once_with(
        chat_id="12345",
        text="<b>Hello</b>",
        parse_mode="HTML",
    )

    gw.app.bot.send_message.side_effect = RuntimeError("Telegram API down")
    assert asyncio.run(_run_ok()) is False

    unconfigured = TelegramHITLGateway(bot_token="", chat_id="your_telegram_chat_id_here")
    assert asyncio.run(unconfigured.send_notification("test")) is False


# ---------------------------------------------------------------------------
# Inline APPROVE / HALF / REJECT, timeout, and fail-closed drift guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "prefix,expected_status,expected_scale",
    [
        ("app", HITLStatus.APPROVED, 1.0),
        ("hlf", HITLStatus.HALF_SIZE, 0.5),
        ("rej", HITLStatus.REJECTED, 0.0),
    ],
)
def test_inline_approval_callbacks(prefix, expected_status, expected_scale):
    gw = _make_running_gateway(timeout_seconds=2, max_slippage_pct=0.003)
    proposal = _make_proposal(entry_price=500.0)
    decision = _make_risk_decision(proposal)

    async def _run():
        task = asyncio.create_task(
            gw.request_approval(
                proposal=proposal,
                decision=decision,
                current_market_price=500.0,
                price_fetcher=lambda: 500.5,  # 0.1% drift <= 0.3%
            )
        )
        await asyncio.sleep(0)
        cb_update, answer_mock = _make_callback_update(
            f"{prefix}_{proposal.proposal_id}", user_id=12345, chat_id=12345
        )
        await gw._handle_callback(cb_update, None)
        result = await task
        return result, answer_mock

    result, answer_mock = asyncio.run(_run())
    answer_mock.assert_awaited_once()
    assert result.status == expected_status
    assert result.scale_factor == expected_scale


def test_request_approval_timeout():
    gw = _make_running_gateway(timeout_seconds=0.05)
    proposal = _make_proposal()
    decision = _make_risk_decision(proposal)

    result = asyncio.run(
        gw.request_approval(
            proposal=proposal,
            decision=decision,
            current_market_price=500.0,
        )
    )
    assert result.status == HITLStatus.TIMED_OUT
    assert result.scale_factor == 0.0
    assert proposal.proposal_id not in gw.pending_futures


def test_post_approval_drift_guard_aborts_and_fails_closed():
    gw = _make_running_gateway(timeout_seconds=2, max_slippage_pct=0.003)
    proposal = _make_proposal(entry_price=500.0)
    decision = _make_risk_decision(proposal)

    async def _run_with_fetcher(fetcher):
        task = asyncio.create_task(
            gw.request_approval(
                proposal=proposal,
                decision=decision,
                current_market_price=500.0,
                price_fetcher=fetcher,
            )
        )
        await asyncio.sleep(0)
        cb_update, _ = _make_callback_update(
            f"app_{proposal.proposal_id}", user_id=12345, chat_id=12345
        )
        await gw._handle_callback(cb_update, None)
        return await task

    # 1% price drift > 0.3% limit -> abort
    drifted = asyncio.run(_run_with_fetcher(lambda: 505.0))
    assert drifted.status == HITLStatus.PRICE_DRIFT_ABORT
    assert drifted.decided_by == "PRICE_DRIFT_GUARD"
    assert drifted.scale_factor == 0.0

    # Live price fetch failure -> fail closed
    def _boom():
        raise ConnectionError("quote timeout")

    unavailable = asyncio.run(_run_with_fetcher(_boom))
    assert unavailable.status == HITLStatus.PRICE_DRIFT_ABORT
    assert unavailable.decided_by == "PRICE_DRIFT_GUARD_NO_PRICE"
    assert unavailable.scale_factor == 0.0


def test_dm_mode_rejects_commands_from_group_chat():
    status_cb = MagicMock(return_value={"mode": "paper"})
    gw = _make_running_gateway(chat_id="12345", status_provider=status_cb)

    group_update, group_reply = _make_message_update(user_id=12345, chat_id=-100555666)
    asyncio.run(gw._handle_status(group_update, None))

    group_reply.assert_not_awaited()
    status_cb.assert_not_called()


def test_kill_cancels_pending_hitl_proposals():
    killed = {"called": False}

    def on_kill():
        killed["called"] = True
        return {"ok": True, "lockfile_path": "trading_halted.lock"}

    gw = _make_running_gateway(chat_id="12345", on_kill=on_kill)
    proposal = _make_proposal()
    decision = _make_risk_decision(proposal)

    async def _run():
        task = asyncio.create_task(
            gw.request_approval(proposal=proposal, decision=decision, current_market_price=500.0)
        )
        await asyncio.sleep(0)
        assert proposal.proposal_id in gw.pending_futures

        kill_update, kill_reply = _make_message_update(user_id=12345, chat_id=12345)
        await gw._handle_kill(kill_update, None)
        result = await task
        return result, kill_reply

    result, kill_reply = asyncio.run(_run())
    assert killed["called"] is True
    assert result.status == HITLStatus.REJECTED
    assert result.decided_by == "KILL_SWITCH"
    assert result.scale_factor == 0.0
    assert "Cancelled <code>1</code> pending HITL proposal(s)" in kill_reply.call_args.args[0]


def test_command_error_hides_raw_exception_details():
    def _boom():
        raise RuntimeError("/secret/path?token=123456:LEAKED")

    gw = _make_running_gateway(chat_id="12345", risk_provider=_boom)
    update, reply = _make_message_update(user_id=12345, chat_id=12345)
    asyncio.run(gw._handle_risk(update, None))

    text = reply.call_args.args[0]
    assert "Check bot logs for details" in text
    assert "LEAKED" not in text
    assert "/secret/path" not in text

