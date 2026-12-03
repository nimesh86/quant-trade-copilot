# Trade Engine Validation & Acceptance Checklist

Generic, configuration-driven acceptance criteria for every change across **Backtest**, **Paper**, and **Live** (`BACKTEST ~~ PAPER ~~ LIVE`).  
All thresholds, windows, lot sizes, and risk limits **must be read dynamically** from `trading_engine/core/trading_rules.py`, `config/app_config.json`, `trading_engine/core/sync_switches.py`, and the active strategy/segment config — never hardcoded.

> **Mandatory Rule**: Read and verify all 6 gates below after every code change before committing or reporting results.

---

## Gate 1: Temporal, Causality & Session-Window Criteria
- **Configured Market & Blocked Windows**:
  - `entry_time` falls within the symbol's configured session hours and outside any configured `blocked_time_slots` and entry cutoff in `DEFAULT_SEGMENT_RULES` / `AppConfig`.
  - `exit_time` is at or before the configured EOD square-off / market close for that segment.
- **No Lookahead / Bar-Close Causality**:
  - Bar-triggered entries execute at or after the signal bar's close timestamp (`signal_bar_ts + bar_interval`), never before the bar closes.
  - `exit_time > entry_time` strictly on every trade. In synthetic bar replay, `exit_time` advances intra-bar (`> entry_time`) and never shares the exact entry timestamp.
  - Strategy evaluation only reads bars/ticks with `timestamp <= now`.
- **Hold-Duration vs. Price-Move Plausibility (Anti-Spike Guard)**:
  - Flag as **FAIL** if a trade closes within a sub-minute/sub-5s window with an extreme option-price move (`|exit_price - entry_price| / entry_price` exceeding plausible spot-delta movement) unless directly backed by a verified print in `tick_data` / `option_chain`.

---

## Gate 2: Pricing, SL/Target & Execution-Bound Criteria
- **Single Consistent Pricing Source per Trade**:
  - In live/real-tick runs: `entry_price` and exit evaluation ticks come from the real tick/bus stream (`tick_data` / `LIVE_BUS_LTP`). Never mix theoretical entry pricing (`BLACK_SCHOLES_GREEKS`) with an unanchored different exit pricer (`estimate_option_premium`).
  - In offline synthetic fallback: exit prices are delta-anchored to `entry_price` using the same pricer.
- **Order & Physical Bounds**:
  - `Target Hit`: `exit_price >= target` (within configured slippage/tick rules) and `gross_pnl > 0`.
  - `Stop Loss Hit`: `exit_price <= sl` (within configured slippage/tick rules) and `gross_pnl < 0`.
  - `Trailing SL Hit`: `exit_price >= entry_price` (`gross_pnl >= 0`) and trailing state only activates after peak gain reaches the configured trigger threshold.
  - Real-tick mode: `entry_price` and `exit_price` lie within the contract's observed `[min_price, max_price]` in `tick_data` for that session.

---

## Gate 3: Capital, Position Sizing & Lot-Integrity Criteria
- **Dynamic Lot Compliance**:
  - `units % get_lot_size(symbol) == 0` and `1 <= lots <= get_max_lots(symbol)` (from `INSTRUMENT_SPECS`).
- **Margin & Risk-Cap Bounds**:
  - `blocked_margin <= available_capital_before` (no negative free capital).
  - Position risk (`|entry_price - sl| * units`) is bounded by the configured `risk_pct` / capital-allocation rules for that run.
- **Ledger Conservation**:
  - `ending_capital == starting_capital + sum(net_pnl)` across all closed trades (within rounding tolerance).

---

## Gate 4: PnL & Transaction Cost Accounting Criteria
- **Exact Trade Accounting**:
  - `gross_pnl == round((exit_price - entry_price) * units, 2)` (with configured slippage accounted for when enabled).
  - `charges > 0` and consistent with `CostCalculator` for the active instrument/exchange.
  - `net_pnl == round(gross_pnl - charges, 2)`.
  - If `gross_pnl > 0` yet `net_pnl < 0` on a small breakeven/trailing exit, verify `charges > gross_pnl` rather than assuming an accounting bug.

---

## Gate 5: Risk-Safeguard & Concurrency Criteria
- **Loss-Streak Safeguards** (from `DEFAULT_SEGMENT_RULES` / active config):
  - Reaching `loss_streak_pause` consecutive net losses enforces `pause_hours` (zero new entries inside the pause window).
  - Reaching `loss_streak_stop` consecutive net losses halts new entries for the rest of the day in that segment.
- **Daily Cap & Concurrency**:
  - Respects configured `max_trades_per_day` (`0` = unlimited when configured).
  - No overlapping active trades in the same segment/concurrency key.

---

## Gate 6: Cross-Engine Parity, Architecture & Git Criteria
- **Parity Alignment (`BACKTEST ~~ PAPER ~~ LIVE`)**:
  - Compare **Trade Count**, **Entry Time Match %**, **Contract Match**, **Exit Time**, and **Net PnL** across Backtest and Paper Simulation on the same data window.
  - Any remaining divergence must map explicitly to a tracked `🟡 Pending` item ID.
- **Single Source of Truth & Configurability**:
  - Shared logic lives in `trading_engine/quant_core/` (no copy-paste across Paper, Live, and Backtest) and is toggleable via `trading_engine/core/sync_switches.py`.
- **Post-Edit Verification & Commit Hygiene**:
  - Re-run `trading_engine/scripts/compare_paper_vs_backtest.py` (and VPS real-tick check when applicable) **after** the final edit.
  - Inspect the full trade-by-trade table in `reports/paper_vs_backtest_comparison.md` (not only the summary).
  - Log verified BT + Paper results in `trading_engine/docs/paper_vs_backtest_discrepancies.md` and make **one clean commit per item**.
