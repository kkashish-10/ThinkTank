# Telegram Control Plane Architecture

**Files**: `ddos-trade-bot/hitl/telegram_bot.py`, `ddos-trade-bot/agents/hitl_gateway_agent.py`, `ddos-trade-bot/core/orchestrator.py`, `ddos-trade-bot/main.py`  
**Library**: `python-telegram-bot` v20+ (async long polling)

## Bi-Directional Control Flow

```mermaid
flowchart TD
    OP["Operator Telegram App (DM or Private Group)"]
    AUTH["Authorization Gate (_is_authorized_message / _is_authorized_callback)<br/>DM: from_user.id == chat_id AND message.chat_id == chat_id<br/>Group (-100...): message.chat_id == chat_id"]
    DENY["Reject Silently / Alert 'Unauthorized user.'<br/>(Warning logged; no portfolio data leaked)"]

    subgraph HANDLERS["TelegramHITLGateway Handlers (hitl/telegram_bot.py)"]
        CMD["CommandHandler (7 Commands)<br/>/help, /status, /positions, /risk, /pause, /resume, /kill"]
        CB["CallbackQueryHandler (Inline Proposal Buttons)<br/>app_id -> 1.0x | hlf_id -> 0.5x | rej_id -> 0.0x"]
        NOTIF["send_notification(text) -> bool<br/>(parse_mode=HTML, best-effort, safe no-op when unconfigured)"]
    end

    subgraph ORCH["MultiAgentOrchestrator Hooks (configure_callbacks)"]
        PRV["Read-Only Providers<br/>get_status_summary(), get_positions_summary(), get_risk_summary()"]
        CTL["Control Callbacks<br/>pause_trading(), resume_trading(), activate_kill_switch()"]
        FUT["asyncio.Future per proposal_id<br/>(pending_futures dict; cancelled on /kill, cleaned in finally)"]
        LF["Physical Lockfile<br/>trading_halted.lock"]
    end

    OP -->|"command or button tap"| AUTH
    AUTH -->|"unauthorized"| DENY
    AUTH -->|"authorized command"| CMD
    AUTH -->|"authorized callback"| CB
    CMD --> PRV
    CMD --> CTL
    CTL -->|"/kill creates (atomic) + cancels futures"| LF
    CTL -.->|"/resume never deletes"| LF
    CB -->|"resolves"| FUT
    ORCH -->|"startup, shutdown, veto, abort, pause, exec"| NOTIF
    NOTIF -->|"HTML-escaped message"| OP
```

## Authorized Command Reference

| Command | Orchestrator Hook | Safety Behavior |
| :--- | :--- | :--- |
| `/help` | `status_provider` | Lists all 7 commands and current operating mode (`paper` / `live`). |
| `/status` | `get_status_summary()` | Reports mode, halted/drawdown/lockfile state, pause flag, open position count, pending HITL proposals, HMM trained status, and Alpaca connection state. |
| `/positions` | `get_positions_summary()` | Copies active positions under `PositionTracker._state_lock` and formats symbol, side, shares, entry, current price, and unrealized P&L. |
| `/risk` | `get_risk_summary()` | **Strictly read-only** (never creates `trading_halted.lock`). Reports equity, cash, daily/peak drawdowns, locked HITL capital, and circuit breaker status. |
| `/pause` | `pause_trading()` | Sets `_paused = True` under `_pause_lock`; suppresses incoming new trade alerts without stopping monitoring. |
| `/resume` | `resume_trading()` | Sets `_paused = False` under `_pause_lock`; if `trading_halted.lock` exists, refuses to delete it silently and warns the operator. |
| `/kill` | `activate_kill_switch()` | Immediately cancels pending HITL futures, sets `_paused = True` in memory, and atomically creates `risk_manager.lockfile_path` (default `trading_halted.lock`). |

## Proactive Notifications (`HITLGatewayAgent.notify()`)

All dynamic values are escaped via `html.escape()` with `parse_mode="HTML"`. Delivery failures are caught and logged so Telegram outages never crash the trading loop, and no internal lock is held across `await send_notification(...)`.

- **Startup & Shutdown (`main.py`)**: Operating mode, Alpaca connection flag, and webhook port (never tokens or secrets).
- **Alert Suppressed (Paused)**: Sent when `/pause` drops an incoming TradingView alert.
- **Risk Guardian Veto**: Symbol, side, and rejection reasons.
- **HITL Aborted**: Sent on `PRICE_DRIFT_ABORT` (drift > `0.3%` or live price unavailable) or `TIMED_OUT` (300s).
- **Execution Blocked (Kill Switch)**: Sent if `trading_halted.lock` is detected right before Step 9 execution.
- **Execution Outcome**: Status (`submitted`, `submitted_short`, `mock_submitted`, `skipped`, `aborted`, `rejected`, or `error`), shares, order ID, or failure reason.
