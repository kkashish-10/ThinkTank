# Telegram Bot Integration Setup & Operations Guide

This guide covers configuring the Telegram Human-in-the-Loop (HITL) approval gateway, authorized bot commands, and proactive lifecycle notifications for `ddos-trade-bot`.

---

## 1. Create a Telegram Bot via `@BotFather`

1. Open Telegram and start a chat with **@BotFather**.
2. Send `/newbot`.
3. Choose a display name (e.g., `ThinkTank Trade Bot`) and a unique username ending in `bot` (e.g., `thinktank_trade_bot`).
4. Copy the HTTP API **Bot Token** returned by `@BotFather` (format: `123456789:ABCdef...`).

---

## 2. Obtain Your `TELEGRAM_CHAT_ID`

### Option A: Personal Direct Message (Recommended)
1. Start a chat with your newly created bot and send `/start` or any message.
2. Open the following URL in your browser (replace `<BOT_TOKEN>` with your token):
   ```text
   https://api.telegram.org/bot<BOT_TOKEN>/getUpdates
   ```
3. Find `"chat":{"id": 123456789, ...}` in the JSON response. That positive integer is your `TELEGRAM_CHAT_ID`.
   *(In DM mode, the bot authorizes incoming callbacks and commands by verifying `from_user.id == TELEGRAM_CHAT_ID`.)*

### Option B: Private Group Chat
1. Create a private Telegram group and add your bot to it.
2. Send a message in the group (for example `/help`).
3. Call `getUpdates` as above and copy the **negative** group `"chat":{"id": -1001234567890}`.
   *(When `TELEGRAM_CHAT_ID` starts with `-`, the bot authorizes incoming callbacks and commands by verifying `message.chat_id == TELEGRAM_CHAT_ID`.)*

---

## 3. Configure `.env` and `config/settings.yaml`

Copy `.env.example` to `.env` inside `ddos-trade-bot/` and set your credentials:

```env
TELEGRAM_BOT_TOKEN=123456789:ABCdefYourRealTokenHere
TELEGRAM_CHAT_ID=123456789
```

Relevant options in `ddos-trade-bot/config/settings.yaml`:

```yaml
hitl:
  enabled: true
  channel: telegram
  approval_timeout_seconds: 300           # Seconds before unapproved proposal auto-expires
  timeout_action: reject
  max_slippage_pct: 0.003                 # 0.3% max live price drift after tap
  require_confirmation_for_paper: false   # Set true to require Telegram tap in paper mode
  require_confirmation_for_live: true     # Always enforced in live mode
  telegram:
    poll_interval_seconds: 2
```

> **Note:** In `--mode live`, missing/placeholder Telegram credentials cause startup to fail closed (`allow_auto_mock=False`). In `--mode paper`, unconfigured credentials fall back to auto-mock approvals and skip notifications.

---

## 4. Verify the Integration

Run the built-in interactive HITL test:

```bash
cd ddos-trade-bot
python main.py --mode paper --test-hitl
```

This dispatches a test `SPY` proposal card with **APPROVE**, **HALF**, and **REJECT** inline buttons to your configured chat and waits for your response.

---

## 5. Authorized Command Reference

All commands require sender authorization matching `TELEGRAM_CHAT_ID`. Unauthorized requests are ignored and logged as warnings without leaking portfolio data.

| Command | Description |
| :--- | :--- |
| `/help` | Lists all available commands and the current operating mode. |
| `/status` | Shows mode, trading halted/lockfile state, pause state, active position count, pending HITL proposals, HMM trained flag, and Alpaca connection state. |
| `/positions` | Lists open positions with symbol, side, shares, average entry, current price, and unrealized P&L. |
| `/risk` | Displays current equity, cash, daily drawdown, peak drawdown, pending HITL locked capital, and circuit breaker / lockfile status (read-only). |
| `/pause` | Sets the in-memory pause flag so incoming TradingView alerts are suppressed without stopping position monitoring or exits. |
| `/resume` | Clears the in-memory pause flag. If the physical emergency lockfile (`trading_halted.lock`) exists, it is **not** deleted automatically—you must remove it manually on the host. |
| `/kill` | Activates the emergency kill switch by creating `risk_manager.lockfile_path` (default `trading_halted.lock`) and pausing new alerts. |

### Inline Proposal Buttons

| Button | Effect |
| :--- | :--- |
| `✅ APPROVE` | Executes full Risk Guardian approved share size (subject to post-approval drift check). |
| `⚡ HALF` | Scales approved share size by `0.5x` (subject to post-approval drift check). |
| `❌ REJECT` | Cancels the proposal and releases locked HITL capital. |

If the live price cannot be fetched or has drifted more than `max_slippage_pct` (default `0.3%`) by the time you tap `APPROVE` or `HALF`, the gateway **fails closed** and aborts the trade (`PRICE_DRIFT_ABORT`).

### Proactive Notifications

When connected, the bot sends HTML-formatted notifications for:
- Bot startup and graceful shutdown (mode, Alpaca connection status, webhook port — never tokens or secrets)
- Suppressed TradingView alerts while paused via `/pause`
- Proposals vetoed by the Risk Guardian
- Proposals aborted by the HITL price-drift guard or timeout
- Trade execution outcomes (`submitted`, `submitted_short`, `mock_submitted`, `skipped`, `aborted`, `rejected`, or `error`)

---

## 6. Security Notes

- **Never commit `.env`** or paste your bot token into source code, issues, or pull requests.
- **Rotate compromised tokens immediately** via `@BotFather` (`/revoke`).
- **Keep `TELEGRAM_CHAT_ID` strictly scoped** to your own user ID or a private group containing only trusted operators.
- **Emergency lockfile safety:** `/kill` creates a physical `trading_halted.lock` file. `/resume` deliberately refuses to delete it silently—inspect open positions and remove the file manually on the host before restarting live trading.
- **HTML escaping:** All dynamic fields rendered in Telegram cards, command replies, and notifications are escaped with `html.escape()` using `parse_mode="HTML"`.
