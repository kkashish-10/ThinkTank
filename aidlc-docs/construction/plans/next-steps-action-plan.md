# Next-Steps Action Plan — Multi-Agent Trading System

**Repository**: `kkashish-10/ThinkTank` (`ddos-trade-bot/`)  
**Base Branch**: `multi-agent-trading-bot-v1` (`217fdc5`)  
**Status**: Proposed  

## Context & Summary

The multi-agent trading system pivot (`217fdc5`) established the core architecture—Pydantic v2 state schemas, forward-only Gaussian HMM, quantitative risk manager with capital reservation locks, 8 specialized agents, FastAPI TradingView webhook listener, Cloudflare tunnel helper, Telegram HITL gateway, and Alpaca bracket order scaffolding.

Before running reliable end-to-end paper trading or merging into `main`, several unwired components, latent runtime/security bugs, missing modules, and documentation drifts need to be resolved.

---

## Prioritized Plan of Action

### Phase 1 — Wire Live Data, Broker Client & Fix Critical Runtime Bugs (P0)

Goal: Replace dry-run/placeholder paths with working `alpaca-py` integration and fix async/HITL correctness bugs so paper trading works end-to-end.

- [ ] **Create `ddos-trade-bot/data/` module** (`__init__.py`, `market_data.py`, `feature_engineering.py`)
  - Implement Alpaca historical & latest OHLCV bar fetching via `alpaca-py` (replacing the missing module referenced by `tests/test_data_market.py`).
  - Implement rolling returns, realized volatility, trend indicators, and HMM feature matrix construction with strict zero look-ahead.
- [ ] **Migrate/replace `ddos-trade-bot/broker/alpaca_client.py`**
  - Replace deprecated `alpaca_trade_api` imports and `pass` stubs with an `alpaca-py` wrapper (`TradingClient` + `StockHistoricalDataClient`) supporting `ALPACA_PAPER=true/false`.
- [ ] **Wire real clients into `core/orchestrator.py`**
  - Inject the initialized `TradingClient` into `PositionTracker(client=...)` and `OrderExecutor(trading_client=...)` instead of `None`.
  - Train/load the HMM detector on real historical features from `data/` and replace the hardcoded `[[0.0, 0.01], [0.005, 0.015]]` placeholder in `process_external_tv_alert()`.
  - Add a proper `idempotency_key` (`f"{symbol}_{side}_{bar_timestamp}"`) check in addition to the 60-second symbol debounce.
- [ ] **Fix async event-loop bug in `tradingview/webhook_server.py`**
  - Change `receive_tradingview_alert` from sync `def` to `async def` so `asyncio.get_running_loop().create_task(alert_callback(alert))` schedules work on the main FastAPI/Telegram event loop instead of falling back to `asyncio.run(...)` in a worker thread.
- [ ] **Move TradingView webhook passphrase to environment variable**
  - Add `TRADINGVIEW_WEBHOOK_PASSPHRASE` to `.env.example` and load it from the environment in `main.py` rather than defaulting to the hardcoded `"thinktank_secure_passphrase"` in `config/settings.yaml`.
  - Reject startup in live/tunnel mode if the passphrase is empty or left as a default placeholder.
- [ ] **Fix Telegram HITL price-drift check & callback auth in `hitl/telegram_bot.py`**
  - Pass a live price-fetcher callback instead of a static pre-approval `current_market_price` float so the 0.3% drift guard compares against the *post-approval* market price after `asyncio.wait_for(...)` returns.
  - Validate `str(query.from_user.id)` (or `str(query.message.chat_id)`) against the configured `self.chat_id` in `_handle_callback` so unauthorized users cannot trigger approvals.
  - Honor `hitl.require_confirmation_for_paper` and `hitl.require_confirmation_for_live` from `config/settings.yaml` inside `agents/hitl_gateway_agent.py`.
  - Never allow silent `AUTO_MOCK` auto-approval when running in `--mode live`.

### Phase 2 — Execution Safety, Reconciliation & Supervisor Loop (P1)

Goal: Harden position lifecycle management and ensure continuous monitoring runs alongside the webhook server.

- [ ] **Run periodic Supervisor & REST reconciliation task in `main.py`**
  - Launch a background `asyncio` task calling `supervisor_agent.process({})` every 60 seconds (instead of only after an executed trade).
- [ ] **Implement Alpaca WebSocket trade-update streaming in `broker/position_tracker.py`**
  - Handle `partial_fill`, `canceled`, `expired`, and `filled` events atomically, updating active share counts and releasing `pending_hitl_capital` on cancels/expirations.
- [ ] **Complete short-order OCO protection in `broker/order_executor.py`**
  - Attach stop-loss/take-profit OCO orders automatically once an initial short limit entry order fills.
- [ ] **Handle all CLI modes in `main.py`**
  - Implement distinct branches for `--mode webhook-only` (skip broker/HMM startup) and `--mode backtest` (invoke backtester once implemented), and prevent accidental live orders in `paper` mode.
- [ ] **Add `MacroSentimentAgent` integration (non-blocking)**
  - Wire an optional economic calendar / news sentiment feed with configurable blackout windows while preserving the safe neutral fallback on API failure.

### Phase 3 — Complete Test Suite & Stubbed Modules (P2)

Goal: Close test coverage gaps and complete remaining Phase 1 modules.

- [ ] **Add missing multi-agent unit tests**
  - `tests/test_telegram_hitl.py` — Callback auth, approve/half/reject, timeout, and live-price drift abort.
  - `tests/test_execution_brackets.py` — Long bracket orders, short easy-to-borrow check, partial fills, and capital lock release.
  - `tests/test_bear_hedging.py` — Cash preservation, inverse ETF (`SH`/`PSQ`) routing, and `max_short_exposure` cap.
- [ ] **Replace stubbed test files**
  - Implement `tests/test_look_ahead.py` and `tests/test_orders.py`.
  - Verify `tests/test_data_market.py` passes against the new `ddos-trade-bot/data/` package.
- [ ] **Implement `backtest/` and `monitoring/` modules**
  - `backtest/backtester.py`, `backtest/performance.py`, `backtest/stress_test.py`.
  - `monitoring/logger.py`, `monitoring/alerts.py`, `monitoring/dashboard.py`.
- [ ] **Optional**: Implement `hitl/whatsapp_client.py` if WhatsApp HITL is still desired alongside Telegram.

### Phase 4 — CI, Documentation & Branch Consolidation (P3)

Goal: Keep repo metadata accurate and automate checks before merging into `main`.

- [ ] **Add GitHub Actions CI workflow** (`.github/workflows/ci.yml`)
  - Install dependencies from `ddos-trade-bot/requirements.txt` and run `pytest` on every push and PR.
- [ ] **Update `ddos-trade-bot/README.md`**
  - Replace the stale `"Phase 1 Complete"` status with the current multi-agent architecture, updated directory tree (`agents/`, `hitl/`, `tradingview/`), env setup (`TRADINGVIEW_WEBHOOK_PASSPHRASE`, Telegram vars), and paper-trading runbook.
- [ ] **Consolidate branches**
  - Review and merge `multi-agent-trading-bot-v1` (currently far ahead of `main` at `a633a33`) into `main` via PR once Phase 1 and CI checks are green.
  - Archive or delete stale branches (`trading-bot`, `trading-bot-design-v1`, `trading-bot-boilerplate-v1`) if no longer needed.

---

## Exit Criteria for Paper-Trading Readiness

1. `pytest tests/` passes with zero broken imports or stub failures (including new HITL, execution, and bear-hedging tests).
2. Sending a signed TradingView webhook alert over a test tunnel runs the full pipeline on real `alpaca-py` paper data, requests Telegram approval with live post-approval drift validation, submits a paper bracket order, and reconciles the position on the 60s heartbeat.
3. No hardcoded secrets or default passphrases remain in tracked config files.
4. `README.md` matches the actual repository layout and CLI behavior.
