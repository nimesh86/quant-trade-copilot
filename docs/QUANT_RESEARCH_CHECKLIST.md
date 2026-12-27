# Quant Research & Model Development Checklist

Mandatory **verification gates** — **not** a restriction on what ideas we explore.

- **Explore freely:** Any hypothesis, feature family, model architecture (linear, GBDT, neural, state-space, regime-switching, meta-labeling, volatility/options structure), labeling scheme, or target is fair game during discovery.
- **Verify strictly:** Before reporting a result as validated, comparing it against the baseline, or promoting it to production, it must pass the gates below.

---

## 1. Data Integrity & Strict Causality
- [ ] **Real-data boundary verified empirically** (no synthetic/constant ratios, no zero-OI corrupted contracts).
- [ ] **Strictly causal expiry & contract selection** — filter `oi > 0` and nearest valid expiry `>= trade_date` using only information known at timestamp `t`. Never use full-day `COUNT(*) DESC` / modal expiry or end-of-day aggregates.
- [ ] **No future-fill contamination** — check `ffill()`/`bfill()` (never `bfill()`), session boundaries, and futures rollover continuity.
- [ ] **Timestamp alignment & unit parity** — explicit timezone (`Asia/Kolkata`) and consistent datetime precision (`datetime64[ns]`) across spot, futures, options, and VIX joins.
- [ ] **Quote completeness reported** — print `%` zero-volume bars, missing option lookups, and skipped trades.

## 2. Feature Hygiene & Stationarity
- [ ] **Scale-free / stationary features only** — no raw price levels (`ema9`, `sma200`, `bollinger_upper`, raw strikes).
- [ ] **Lag-leakage sanity check passed** — verify shifting features backward (`lag = 1m, 5m, 15m`) does not cause an unnatural collapse to `0.50` AUC (catches hidden same-bar leaks).
- [ ] **Sign stability checked strictly inside training folds** (never peek at locked OOS to select or prune features).
- [ ] **Feature dominance audited** — flag any single feature contributing `> 20%` of model importance.
- [ ] **Live availability verified** — every feature used in backtest/training must be computable identically in Paper & Live daemons (single source of truth).

## 3. Labeling, Chop Handling & Sample Independence
- [ ] **Report unconditional outcomes** — never train/evaluate *only* on clean directional bars (`y ∈ {0, 1}`) and interpret `P` as real-time win probability. Always report `TARGET %`, `SL %`, and `TIMEOUT/EOD %` across **all** candidate bars.
- [ ] **Account for label overlap / serial correlation** — apply non-overlapping sampling, sample-uniqueness weighting, or block-level diagnostics; report **independent trading days** alongside raw bar count.
- [ ] **Same-bar ambiguity handled conservatively** — SL-first on intrabar high/low ties; report ambiguity rate.

## 4. Splits, Purging & Multiple-Testing Control (Anti-Snooping)
- [ ] **Three-way chronological split** with **purge gap ≥ max label horizon** (plus embargo where needed):
  1. `Train`
  2. `Validation / CV` (used for **all** feature, model, R:R, half-life, and threshold decisions)
  3. **`Locked Final Test / OOS`** (touched **once** after freezing a single candidate config)
- [ ] **No OOS hyperparameter picking** — if a parameter (`threshold`, `half-life`, `R:R`, `horizon`, `strike`, `cap_frac`) is changed after viewing OOS results, that window is **burned** and no longer counts as OOS.
- [ ] **Track total trials tested** — account for selection bias (multiple-testing penalty / Deflated Sharpe intuition).
- [ ] **Include a simple linear baseline** (e.g., Logistic Regression) alongside tree/ensemble models to prove signal comes from real market physics, not memorization.

## 5. Exact Baseline Parity (Apples-to-Apples)
- [ ] **Identical filters & simulator rules** when comparing any new model against the official baseline (`BENCHMARK.md`): same date range, `capital`, `sizingMode`, `max_lots`, `dte` rule, `min_option_price`, `blockedTimeSlots`, `cooldown`, `freeze_lots`, and charge schedule.
- [ ] **Reproduce baseline down to the paisa first** before evaluating any challenger.
- [ ] **Never compare different leverage settings** (e.g., `cap=70% / max_lots=100` vs `cap=50% / max_lots=50`) as if the difference were model alpha.

## 6. Execution Realism, Costs & Drawdown
- [ ] **Always show fixed 1-lot results** alongside compounding results (separates true edge per trade from compounding/path effects).
- [ ] **Latency test passed** — evaluate realistic `t+1` bar entry (not just signal-bar `close[t]`).
- [ ] **Multi-level friction stress test** — report `slippage_per_side` across `₹0.0`, `₹0.5`, `₹1.0`, and `₹1.5` (and consider size-scaled impact above `NSE_FREEZE_LOTS = 27`).
- [ ] **Exact statutory costs** via `CostCalculator` (brokerage per slice + STT + exchange txn + SEBI + stamp + GST).
- [ ] **Report both closed-trade DD and intrabar MTM DD** (peak-to-trough unrealized drawdown while holding positions).

## 7. Stability & Statistical Validation
- [ ] **Month-by-month breakdown** (trades, WR%, option pts, net PnL) — no hidden reliance on 1 lucky month.
- [ ] **Direction symmetry check** (`BUY_CE` vs `BUY_PE` trades, WR%, pts).
- [ ] **Exit-reason breakdown** (`TARGET`, `SL`, `HORIZON`, `TIME_EXIT`).
- [ ] **Monte Carlo robustness** (bootstrap CI on 1-lot PnL & trade-order shuffle 95% max DD).
- [ ] **Sensitivity / plateau check inside CV** — nearby thresholds & parameters should still perform smoothly (no brittle spike).

## 8. SEBI, Exchange (NSE/BSE) & Government Regulatory Compliance
- [ ] **STT & statutory tax schedule current** — `0.15%` STT on option sell value (verify against latest Finance Act / exchange circular before every live release), exchange transaction fee (NSE vs BSE), SEBI turnover fee (`₹10/crore`), buy-side stamp duty (`0.003%`), and `18%` GST on `(brokerage + exchange txn + SEBI)` via `CostCalculator`.
- [ ] **No ITM-expiry STT trap** — square off all intraday option positions before close (`15:15 IST`) so exercised ITM options do not incur intrinsic-value STT.
- [ ] **Single source of truth for lot sizes & freeze limits** — verify current NSE/BSE circulars for lot size (`NIFTY = 65`) and per-order freeze quantity (`NIFTY = 27 lots / 1,755 qty` per slice), and keep `trading_rules.py`, `costs.py`, and `self_engine/core.py` identical. *(Known drift to fix: `BANKNIFTY` is `30` in `costs.py` / `self_engine/core.py` vs `15` in `trading_rules.py`.)*
- [ ] **Upfront margin & cash affordability** — 100% option buyer premium blocked upfront (no unmodeled leverage), peak-margin compliance, and slice-aware brokerage (`₹20/order/slice`).
- [ ] **Regulatory expiry rules** — account for SEBI's single weekly expiry per exchange and exchange expiry-day shifts (e.g., NIFTY Thu → Tue); never hardcode weekday for expiry detection.
- [ ] **F&O ban / MWPL & client position limits** — enforce `MWPL >= 95%` / F&O ban & Z-group checks (`regulatory_guard.py`) for stock derivatives and OI/position limits for large index sizing.
- [ ] **SEBI Retail Algo / Broker API limits** — respect static IP, broker orders-per-second (OPS) rate limits, order-to-trade ratio (OTR) caps, mandatory Algo ID tagging (where applicable), and daily 2FA/session expiry handling.
- [ ] **Market hours & circuit breakers** — trade only within regular continuous session (`09:15–15:30 IST`), honor exchange price bands/halt states, and handle market-wide circuit breakers safely.
- [ ] **Tax treatment disclosed** — clearly state that backtest equity curves are **pre-income-tax** (Indian F&O profits are non-speculative business income).

## 9. Operational Safety, Reproducibility & Drift Monitoring
- [ ] **Historical contract spec awareness** — when backtesting across years, note/handle NSE/BSE lot-size and freeze-limit revisions (do not silently assume today's `65` lot / `27` freeze applied historically).
- [ ] **Pre-registered test criteria** — before running the **final** OOS validation, write down the frozen config and pass/fail criteria (exploration stays free on Train/CV; only final evaluation is locked).
- [ ] **Option liquidity & missing-quote handling** — check bid-ask spread / Best-5 depth where available, handle holidays/special sessions (e.g., Muhurat trading), and never invent an exit price on missing/stale option bars.
- [ ] **Live safety & execution fault handling** — verify daily max-loss kill-switch, consecutive-loss halt, partial-fill / rejected freeze-slice reconciliation, and WebSocket stale-tick guard.
- [ ] **Reproducibility & drift tracking** — save dataset bounds/hash, Git SHA, seeds, and library versions (`xgboost`/`catboost` parity — resolve pickle version warnings) in every model manifest; define live feature/prediction drift monitoring and disarm/retrain triggers.

## 10. Pre-Production Promotion Gate
- [ ] **All numbers verified on the production VPS** using the same `BacktestEngine` / TimescaleDB path as the UI/API.
- [ ] **Zero silent divergence** across Backtest, Paper, and Live (all call shared SSOT functions).
- [ ] **No production file edited or deployed** until user reviews and approves the verified report.
