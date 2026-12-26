# End-to-End Architecture & Alert Pipeline

**Branch Snapshot**: `feat/telegram-bot-integration` (`bea6fb8`, includes Phase 1 PR #2 + Telegram Bot Integration PR #3)  
**Entry Points**: `ddos-trade-bot/main.py` → `ddos-trade-bot/tradingview/webhook_server.py` → `ddos-trade-bot/core/orchestrator.py`

## Overview Diagram

```mermaid
flowchart TD
    subgraph INGRESS["Ingress & Security Layer"]
        TV["TradingView Pine Script Alert (JSON + passphrase)"]
        CF["Cloudflare Quick Tunnel (--tunnel, optional)"]
        WH["FastAPI async POST /webhook/tradingview\n(30 req/min limiter, Pydantic 422, compare_digest, task set)"]
        SG["Startup Gate (main.py)\n(env passphrase, live confirm, paper_trading guard)"]
        TV --> CF --> WH
        TV -.->|"direct local POST"| WH
    end

    subgraph ORCH["MultiAgentOrchestrator (core/orchestrator.py)"]
        S1["1. Idempotency & Debounce\n({SYMBOL}_{SIDE}_{BAR_TS}, 10k/24h, 60s symbol+side)"]
        S2["2. Halt, Lockfile & Pause Gates\n(trading_halted OR trading_halted.lock OR is_paused)"]
        S3["3. TechnicalAgent\n(Alert -> TechnicalSignal, default +-2% SL / +-4% TP)"]
        S4["4. MacroSentimentAgent\n(Neutral fallback; supports blackout override)"]
        S5["5. QuantRegimeAgent (HMM)\n(Forward-only, variance sorted; fallback NEUTRAL_CHOPPY)"]
        S6["6. CIOPortfolioAgent\n(Consensus >= 0.65; declines SELL/EXIT/CLOSE)"]
        S7["7. RiskGuardianAgent + RiskManager\n(1% sizing, caps, CBs, reserve pending_hitl_capital)"]
        S8["8. HITLGatewayAgent -> TelegramHITLGateway\n(HTML card, APPROVE/HALF/REJECT, 300s timeout, 0.3% live drift)"]
        S9["9. ExecutionAgent -> OrderExecutor\n(to_thread + _trading_lock; SELL rejected all modes)"]
        S10["10. SupervisorAgent -> PositionTracker\n(to_thread + _trading_lock; REST reconcile + atomic save)"]

        S1 --> S2
        S2 -->|"pass"| S3
        S2 -->|"pass"| S4
        S2 -->|"pass"| S5
        S3 --> S6
        S4 --> S6
        S5 --> S6
        S6 -->|"TradeProposal"| S7
        S7 -->|"approved + locked"| S8
        S8 -->|"APPROVED / HALF_SIZE"| S9
        S9 --> S10
        S8 -.->|"reject / timeout / drift / exc -> release_capital()"| S7
    end

    subgraph INFRA["Broker, Market Data & Persistence Layer"]
        AC["AlpacaClient (alpaca-py)\n(TradingClient + DataClient, Sort.DESC, tf.amount, ALPACA_DATA_FEED)"]
        MD["MarketDataFetcher + FeatureEngineer\n((symbol, timeframe) TTL cache, strict MultiIndex, causal features)"]
        PS["Persistence & Lockfile\n(data/state_snapshot.json atomic replace + trading_halted.lock)"]
        MD --> AC
    end

    SG -.->|"initializes"| ORCH
    WH -->|"loop.create_task()"| S1
    S5 -.->|"to_thread(_get_hmm_features)"| MD
    S8 -.->|"to_thread(_get_live_price)"| MD
    S9 -.->|"submit_order / get_asset"| AC
    S10 -.->|"get_account / get_all_positions"| AC
    S10 -.->|"temp + fsync + os.replace"| PS
    S2 -.->|"checks exists()"| PS
```

## Key Pipeline Notes

- **Ingress (`tradingview/webhook_server.py`, `tradingview/alert_parser.py`)**:
  - Pydantic `@field_validator` normalizes `ticker` (`.strip().upper()`, rejects blank) and validates `action` (`BUY`, `LONG`, `SELL`, `EXIT`, `EXIT_LONG`, `CLOSE`, `SHORT`, `SELL_SHORT`) returning HTTP `422` on invalid payloads.
  - Constant-time `secrets.compare_digest()` checks `TRADINGVIEW_WEBHOOK_PASSPHRASE` (fails closed when empty).
  - Background tasks are tracked in a strong-reference `set` with a `done_callback` logging unhandled exceptions.
- **Startup Gate (`main.py`)**:
  - Refuses empty or known placeholder passphrases in `live` or `--tunnel` mode; returns `""` for placeholders in non-tunnel `paper` mode so requests are rejected.
  - Prompts for `'YES I UNDERSTAND THE RISKS'` *before* initializing Alpaca LIVE or Telegram polling.
  - Raises `ValueError` if `--mode paper` is launched with `broker.paper_trading: false` in `config/settings.yaml`.
- **Fail-Closed Fallbacks**:
  - Untrained HMM or feature fetch failure falls back to conservative `RegimeType.NEUTRAL_CHOPPY` (`confidence=0.50`, `is_stable=False`).
  - `CIOPortfolioAgent` declines `OrderSide.SELL` (`EXIT`/`CLOSE`) and `OrderExecutor` rejects `OrderSide.SELL` across both mock and live paths until a dedicated position-closing flow is implemented.
  - Post-approval HITL drift check fetches a live price via `asyncio.to_thread(self._get_live_price, symbol)`; returns `None` on failure and aborts with `PRICE_DRIFT_ABORT` instead of computing `0.0%` drift against the stale alert price.
- **Planned (Not Yet Wired)**:
  - Periodic 60-second background supervisor heartbeat, WebSocket fill streaming, short OCO stop attachment, `backtest/`, and `monitoring/` remain Phase 2–3 work.
