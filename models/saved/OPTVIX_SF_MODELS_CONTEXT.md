# Opt+VIX Scale-Free Models — Reference Context

**Last Updated:** 2026-12-26  
**Checkpoint Commit (CFG2 baseline):** `51b0fea` on branch `feat/6m-dual-regime-and-clean-replay` (with `puredir_v3` & 3-year data added locally/VPS after `51b0fea`)  
**VPS Host:** `root@160.250.205.128` · App Dir: `/opt/quant-trade-copilot` · Service: `quant-trade-copilot` (`https://kesarisoft.com`)

---

## 1. Stored Model Locations (Local & VPS)

| Profile Key | Model File / Bundle | Metadata File | Local Paths | VPS Path |
| :--- | :--- | :--- | :--- | :--- |
| **`cfg2`** *(Sniper, XGBoost)* | `xgboost_optvix_sf_NIFTY_cfg2_till20260630.joblib` | `xgboost_optvix_sf_NIFTY_cfg2_till20260630_meta.json` | `models/saved/` & `self_engine/artifacts/` | `/opt/quant-trade-copilot/models/saved/` |
| **`active_cb`** *(Active, CatBoost)* | `catboost_optvix_sf_active_NIFTY_35_20_h60_till20260630.cbm` | `catboost_optvix_sf_active_NIFTY_35_20_h60_till20260630_meta.json` | `models/saved/` & `self_engine/artifacts/` | `/opt/quant-trade-copilot/models/saved/` |
| **`puredir_v3`** *(5-Seed CB+XGB Ensemble)* | `optvix_puredir_v3_NIFTY_h120_till20260630/` | `manifest.json` & `BENCHMARK.md` (inside bundle) | `models/saved/optvix_puredir_v3_NIFTY_h120_till20260630/` | `/opt/quant-trade-copilot/models/saved/` |

> **Legacy models (untouched, kept for reference):**  
> `models/saved/macro_model.pkl`, `models/saved/expiry_model.pkl`, `models/saved/sensex_macro_model.pkl`, `models/saved/crude_macro_model.pkl`, `models/saved/gold_macro_model.pkl`.

---

## 2. Shared Data Sources (Verified 2026-12-26)

| Dataset | Local Source | VPS TimescaleDB Table | Real Coverage | Rows |
| :--- | :--- | :--- | :--- | ---: |
| **NIFTY Spot 1m** | `data/historical/raw/NIFTY_SPOT_1min_5y_raw_2021-12-19_2026-12-18.csv` | `minute_candles` (`symbol='NIFTY'`) | `2023-11-15 → 2026-12-18` (VPS) / `2021-12-20 → 2026-12-18` (CSV) | `287,092` (VPS) |
| **NIFTY Options 1m** | `/Users/admin/Documents/Nimesh/Projects/TNNM/HistoricalData/tnnm_options.duckdb` (`options_1m`) | `option_minute_candles` (`symbol LIKE 'NIFTY%'`) | `2023-12-29 → 2026-12-15` | `6,002,257` |
| **NIFTY Option Chain** | Same (synced with 3-year broker data) | `option_chain` (`underlying='NIFTY'`) | `2023-12-29 → 2026-12-24` *(real)* | `7,942,225` total |
| **India VIX 1m** | `tnnm_options.duckdb` (`india_vix_1m`) | `india_vix_1m` hypertable + `minute_candles` (`symbol='INDIAVIX'`) | `2023-12-29 → 2026-12-18` | `281,186` |

> **Data Integrity Note:** Verified empirically on `2026-12-26` — `options_1m`, `option_minute_candles`, and `india_vix_1m` contain **real 3-year data from `2023-12-29` onward**. Only the older `2023-01-02 → 2023-12-28` rows remaining in VPS `option_chain` still have fixed `volume/oi = 0.1500` (`stddev = 0.0000`). Always filter `option_chain` / training windows to **`2023-12-29` onward**.

---

## 3. Model Specifications & Verified VPS Results

All profiles share **`TRAILING_SL_ENABLED = False`**, **`5m` post-exit cooldown**, **`09:20–15:00` entry window**, **`15:15` EOD square-off**, **`₹20/order/slice` Kite charges**, and **`27`-lot NSE freeze slice** (`lot_size=65`).

| Spec / Verified Metric (`Jul → Dec 2026` OOS, `₹20k`, `cap_50pct`) | `cfg2` (XGBoost Sniper) | `active_cb` (CatBoost Active) | `puredir_v3` (5-Seed CB+XGB) |
| :--- | :--- | :--- | :--- |
| **Features** | 63 scale-free (44 spot + 19 opt/VIX) | 63 scale-free (44 spot + 19 opt/VIX) | 81 drift-free causal (z-scores, ADR, eff. ratio, wall skew) |
| **Training Window** | `2025-06-19 → 2026-06-30` *(pre-3y backfill)* | `2025-06-19 → 2026-06-30` *(pre-3y backfill)* | `2023-12-29 → 2026-06-30` *(3-year real data)* |
| **ATR-Relative Barriers** | `T = 4.5× atr_5m` `[40..120]` / `SL = 2.25× atr_5m` `[20..65]` (`2.0:1` R:R) | `T = 3.5× atr_5m` `[30..90]` / `SL = 2.0× atr_5m` `[18..55]` (`1.75:1` R:R) | `T = 5.0× atr_5m` `[45..140]` / `SL = 2.5× atr_5m` `[22..75]` (`2.0:1` R:R) |
| **Horizon (Max Hold)** | `90 min` | `60 min` | `120 min` *(enforced)* + `skip_expiry=True` |
| **Default Threshold / Margin** | `P >= 0.42` / `0.05` | `P >= 0.42` / `0.04` | `P >= 0.63` / `0.0` |
| **Trailing SL** | **DISABLED** | **DISABLED** | **DISABLED** |
| **VPS Trades** | `81` | `163` | `185` |
| **VPS Win Rate** | `51.9%` | `52.8%` | `48.1%` (`47.0%` @ ₹0.5/side slip) |
| **VPS Net P&L** | `+₹88,246.43` | `+₹147,111.90` | `+₹540,101.93` (`+₹250,329.68` @ ₹0.5/side slip) |
| **VPS Final Equity** | `₹108,246.43` | `₹167,111.90` | `₹560,101.93` (`₹270,329.68` @ ₹0.5/side slip) |
| **VPS Max Drawdown** | `27.7%` | `39.5%` | `40.8%` (`59.3%` @ ₹0.5/side slip) |
| **VPS Profit Factor** | `2.56` | `2.90` | `2.51` (`2.24` @ ₹0.5/side slip) |

---

## 4. Single-Source-of-Truth Architecture (Backtest ↔ Paper ↔ Live)

| Layer | File | Role |
| :--- | :--- | :--- |
| **Shared SSOT Core** | `trading_engine/quant_core/strategies/optvix_sf_core.py` | Feature computation (`compute_optvix_sf_features`, `compute_puredir_v3_features`), barriers (`compute_atr_barriers`), signals (`make_3class_signals`), live signal (`evaluate_optvix_sf_live_signal`), fixed exit (`evaluate_optvix_sf_live_exit`), `PureDirV3Ensemble`, `MODEL_PROFILES`, `TRAILING_SL_ENABLED = False`. |
| **Backtest Adapter** | `trading_engine/backtest_engine/optvix_sf_engine.py` | Reads TimescaleDB directly (`psycopg2`), runs `optvix_sf_core.py`, applies `CostCalculator` (`₹20/order/slice`, `27`-lot slice). |
| **Router** | `trading_engine/backtest_engine/engine.py` | Routes `optvix_sf_cfg2`, `optvix_sf_active_cb`, `optvix_puredir_v3`, and `NIFTY + auto` to `OptVixSFBacktestEngine`. |
| **Paper Daemon** | `trading_engine/live_engine/paper_trade_daemon.py` | Runs `optvix_puredir_v3` locally (`data/paper_trade_state.json`); bypasses legacy `NMS`/`Sniper`/`dual_xgboost_macro` when an `optvix*` profile is selected. Logs optional top-5 bid/ask `entry_depth_snapshot`. |
| **Live Daemon** | `trading_engine/live_engine/live_trade_daemon.py` | Calls the exact same `evaluate_optvix_sf_live_signal` / `evaluate_optvix_sf_live_exit` hooks. |
| **UI Dropdowns** | `trading_engine/web/static/index.html` | `#bt-strategy-select` (Backtest) & `#cfg-paper-strategy` (Paper/Live config) expose the Opt+VIX profiles. |
| **API Defaults** | `trading_engine/web/quant_router.py`, `studio_router.py` | Default `sizingMode = "cap_50pct"` for `optvix*` strategies. |
| **Charges SSOT** | `trading_engine/quant_core/costs.py` | `CostCalculator.calculate_charges()` (Kite flat `₹20/order/slice` + NSE statutory taxes). |

---

## 5. Multi-Stage ATR TSL Research Summary (Frozen, Not Enabled)
- Early arming (`0.8R–1.0R`) raised WR slightly (`54–56%`) **but cut average win nearly in half** and hurt net profit (`+₹35.1k → +₹18.6k–₹24.1k` on 1-lot).
- Only late arming (**`L6_SOFT_ARM_EOD`**: `+1.25R → BE + 0.25×atr_5m`, `+2.0R → peak ∓ 1.5×atr_5m`, `+3.0R → peak ∓ 1.0×atr_5m`) stayed competitive (`5/6` positive months), while **No-TSL** still beat it slightly under `₹0.50/side` slippage (`+₹39.4k` vs `+₹36.2k`).
- **Current default:** `TRAILING_SL_ENABLED = False` across all 3 modes.
