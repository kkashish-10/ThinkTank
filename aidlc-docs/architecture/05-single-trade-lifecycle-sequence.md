# Single Trade Lifecycle — Sequence Diagram

**Branch Snapshot**: `feat/telegram-bot-integration` (`bea6fb8`)  
**Entry Path**: `POST /webhook/tradingview` → `MultiAgentOrchestrator.process_external_tv_alert()`

This sequence diagram traces one TradingView alert from webhook receipt through deduplication, halt/pause gates, intelligence agents, CIO synthesis, Risk Guardian capital lock, Telegram HITL approval with fail-closed live price drift validation, offloaded Alpaca bracket execution, supervisor reconciliation, and proactive notification.

```mermaid
sequenceDiagram
    autonumber
    participant TV as TradingView Alert
    participant WH as FastAPI Webhook
    participant OR as Orchestrator
    participant MD as MarketData / HMM
    participant AG as Tech / Macro / CIO
    participant RG as RiskGuardian / RiskMgr
    participant TG as TelegramHITLGateway
    participant OP as Operator (Telegram)
    participant EX as Execution / OrderExecutor
    participant SV as Supervisor / PosTracker
    participant AL as Alpaca API (alpaca-py)

    TV->>WH: POST /webhook/tradingview (JSON + passphrase)
    Note over WH: Rate limit (30/min), Pydantic validator (422), compare_digest (401)
    WH-->>TV: HTTP 200 accepted (background task tracked in set)
    WH->>OR: loop.create_task(process_external_tv_alert)

    rect rgba(120, 120, 120, 0.08)
        Note over OR: Gates 1 & 2 (Event Loop)
        OR->>SV: get_snapshot(pending_hitl_capital) (copies dict under _state_lock)
        OR->>OR: Check trading_halted OR trading_halted.lock OR is_paused()
        OR->>OR: If open: _is_duplicate_or_debounced (key + 60s symbol+side)
    end

    alt Halted, paused, or duplicate
        opt Bot is paused via /pause
            OR->>TG: notify("Alert Suppressed (Paused)")
        end
        OR-->>WH: return rejected / paused / suppressed
    else Gates passed
        OR->>AG: TechnicalAgent.process(tv_alert) -> TechnicalSignal
        OR->>AG: MacroSentimentAgent.process() -> Neutral (or blackout)
        OR->>MD: await to_thread(_get_hmm_features, symbol) (TTL cache in MD)
        MD->>AL: get_stock_bars (Sort.DESC, _data_lock)
        AL-->>MD: OHLCV bars (restored ascending)
        MD-->>OR: Causal features (returns, volatility)
        alt HMM trained & features valid
            OR->>MD: QuantRegimeAgent.process(features) -> MarketRegimeState
        else Untrained or fetch failure
            OR->>OR: Fallback NEUTRAL_CHOPPY (conf 0.50, unstable)
        end

        OR->>AG: CIOPortfolioAgent.process(regime, macro, tech, equity)
        alt Blackout, SELL/EXIT/CLOSE, bear cash, or consensus < 0.65
            AG-->>OR: None
            OR-->>WH: return declined_by_cio
        else Proposal generated
            AG-->>OR: TradeProposal
            OR->>RG: RiskGuardianAgent.process(proposal, snapshot)
            Note over RG: 1% risk sizing, caps, CBs; reserve_capital() under RLock

            alt Vetoed by Risk Guardian
                RG-->>OR: RiskDecision(approved=False)
                OR->>TG: notify("Risk Veto" + reasons)
                OR-->>WH: return vetoed_by_risk_guardian
            else Approved & capital reserved
                RG-->>OR: RiskDecision(approved=True)
                OR->>TG: HITLGatewayAgent.process(proposal, decision, price_fetcher)

                alt Paper mode & require_confirmation_for_paper=false
                    TG-->>OR: HITLDecision(APPROVED, 1.0x, PAPER_AUTO)
                else Confirmation required (live or paper tap)
                    TG->>OP: Send HTML proposal card (APPROVE / HALF / REJECT)
                    Note over TG: await asyncio.wait_for(future, 300s)
                    alt Operator taps APPROVE or HALF (authorized DM/group)
                        OP-->>TG: Callback app_id / hlf_id
                        TG->>MD: await to_thread(_get_live_price, symbol)
                        MD->>AL: get_stock_latest_trade (feed, _data_lock)
                        Note over MD,AL: Falls back to 1-bar close (use_cache=False) if trade unavailable
                        alt Live price None / error OR drift > 0.3%
                            TG-->>OR: HITLDecision(PRICE_DRIFT_ABORT, 0.0x)
                            OR->>RG: release_capital(proposal_id)
                            OR->>TG: notify("HITL Aborted: PRICE_DRIFT_ABORT")
                            OR-->>WH: return rejected_by_hitl
                        else Live drift <= 0.3%
                            TG-->>OR: HITLDecision(APPROVED 1.0x or HALF_SIZE 0.5x)
                        end
                    else Operator taps REJECT or /kill cancels future
                        OP-->>TG: Callback rej_id (or KILL_SWITCH)
                        TG-->>OR: HITLDecision(REJECTED, 0.0x)
                        OR->>RG: release_capital(proposal_id)
                        OR-->>WH: return rejected_by_hitl
                    else 300s timeout expired
                        TG-->>OR: HITLDecision(TIMED_OUT, 0.0x)
                        OR->>RG: release_capital(proposal_id)
                        OR->>TG: notify("HITL Aborted: TIMED_OUT")
                        OR-->>WH: return rejected_by_hitl
                    else Exception raised during HITL
                        OR->>RG: release_capital(proposal_id) (except BaseException)
                    end
                end

                Note over OR: Pre-execution check: trading_halted.lock exists? -> release + notify + reject

                Note over OR,EX: Step 9 — Offloaded Worker Thread (_trading_lock)
                OR->>EX: await to_thread(_execute_sync, proposal, risk, hitl)
                alt BUY (long or inverse ETF SH/PSQ)
                    EX->>AL: submit_order(GTC Limit Bracket: entry + TP + SL)
                else SHORT
                    EX->>AL: get_asset(symbol) easy_to_borrow check
                    EX->>AL: submit_order(GTC Limit Sell; OCO is Phase 2)
                else SELL (safety guard)
                    EX-->>OR: rejected (mock & live)
                end
                EX->>RG: finally: release_capital(proposal_id)
                EX-->>OR: exec_result (submitted / submitted_short / mock_submitted / skipped / aborted / rejected / error)

                Note over OR,SV: Step 10 — Offloaded Worker Thread (_trading_lock)
                OR->>SV: await to_thread(_supervise_sync)
                SV->>AL: get_account() + get_all_positions()
                SV->>SV: Update active_positions under _state_lock + atomic save (0.0 locked)
                SV->>RG: check_circuit_breakers(equity, opening, peak)
                SV->>SV: Atomic write data/state_snapshot.json (with pending_hitl_capital)
                SV-->>OR: updated SystemStateSnapshot

                OR->>TG: notify("Execution Outcome" + status, shares, order_id)
                OR-->>WH: return exec_result
            end
        end
    end
```

## Key Lifecycle Invariants

- **Capital Lock Guarantee**: Once `RiskManager.reserve_capital()` locks notional capital in Step 7, it is guaranteed to be released on every exit path — HITL reject, 300s timeout, drift abort, HITL exception (`except BaseException`), or inside `ExecutionAgent.process()`'s `finally` block.
- **No Stale-Price Approvals**: Drift validation compares the proposal's `entry_target_price` against a fresh post-approval trade price fetched inside `asyncio.to_thread()`. If live price lookup fails, the trade fails closed (`PRICE_DRIFT_ABORT`).
- **Acyclic Locking & Non-Blocking Loop**: Blocking Alpaca calls run on worker threads serialized by `_trading_lock` (trading client) and `_data_lock` (data client). Telegram API notifications never execute while holding any internal lock.
- **Consistent `SELL` Safety**: `CIOPortfolioAgent` declines `SELL`/`EXIT`/`CLOSE` proposals before sizing, and `OrderExecutor` independently rejects `OrderSide.SELL` in both mock and live modes until a dedicated close-position flow is implemented.
