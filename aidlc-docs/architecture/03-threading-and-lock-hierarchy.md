# Threading Model & Lock Hierarchy

**Status**: Round 4 Verified — Acyclic / Deadlock-Free (`22d4eca`, preserved in `bea6fb8`)

Blocking `alpaca-py` HTTP calls (`requests.Session`) and CPU-heavy HMM training are offloaded from the main `asyncio` event loop into `asyncio.to_thread()` worker threads. Shared mutable state is guarded by an acyclic lock hierarchy so concurrent webhooks cannot race or deadlock.

## Execution Contexts & Lock Hierarchy

```mermaid
flowchart LR
    subgraph LOOP["Main asyncio Event Loop"]
        WH["FastAPI /webhook/tradingview"]
        TG["Telegram Polling & Commands"]
        AG["Technical / Macro / CIO Agents"]
        RG["RiskGuardianAgent<br/>(validate + reserve/release)"]
        HITL["HITLGatewayAgent<br/>(asyncio.wait_for + notify)"]
    end

    subgraph WORKERS["Worker Threads (asyncio.to_thread)"]
        REC["_reconcile_sync()"]
        EXE["_execute_sync()"]
        SUP["_supervise_sync()"]
        HMM["train_hmm() / _get_hmm_features()"]
        PX["_get_live_price()"]
    end

    subgraph LOCKS["Acyclic Lock Hierarchy"]
        TL["Outer: _trading_lock (Lock)"]
        SL["Leaf: PositionTracker._state_lock (RLock)"]
        RL["Leaf: RiskManager._lock (RLock)"]
        DL["Leaf: AlpacaClient._data_lock (Lock)"]
        CL["Leaf: MarketDataFetcher._cache_lock (Lock)"]
        FL["Leaf: _feature_cache_lock (Lock)"]
        PL["Leaf: _pause_lock (Lock)"]
        TL --> SL
        TL --> RL
    end

    REC --> TL
    EXE --> TL
    SUP --> TL
    RG --> RL
    HITL -.->|"await to_thread"| PX
    HMM --> FL
    HMM --> DL
    HMM --> CL
    PX --> DL
    TG --> PL
    TG --> SL
    TG --> RL
```

## Concurrency Invariants

1. **Strictly Acyclic Lock Order**:
   - `MultiAgentOrchestrator._trading_lock` (`threading.Lock`) is strictly **outer** and serializes all `TradingClient` calls across `_reconcile_sync()`, `_execute_sync()`, and `_supervise_sync()`.
   - `PositionTracker._state_lock` (`RLock`) and `RiskManager._lock` (`RLock`) are strictly **leaf** locks — neither acquires the other or `_trading_lock`.
   - `AlpacaClient._data_lock`, `MarketDataFetcher._cache_lock`, `_feature_cache_lock`, and `_pause_lock` are independent leaf locks.
2. **No Locks Across `await` or Telegram Network I/O**:
   - `await send_notification(...)` and Telegram API calls never run while holding `_trading_lock`, `_state_lock`, `_lock`, or `_pause_lock`.
3. **Copy-on-Read Snapshots & Atomic Persistence**:
   - `PositionTracker.get_snapshot()` and `save_snapshot()` copy `dict(self.active_positions)` under `_state_lock` so callers never iterate a live mutable dict.
   - `state_snapshot.json` is written atomically via `NamedTemporaryFile` (same directory) + `flush()` + `os.fsync()` + `os.replace()`.
4. **Known Minor Round 4 Nits (Non-Blocking)**:
   - `PositionTracker.save_snapshot()` assigns `tmp_path = tmp_file.name` after `write()`/`flush()`/`fsync()`; moving it immediately inside the `with` block ensures cleanup on `ENOSPC`.
   - `RiskManager.validate_proposal()` reads `self.pending_hitl_capital` twice and updates `last_trade_date` / `daily_trade_count` outside `self._lock` (safe under single event-loop validation today).
