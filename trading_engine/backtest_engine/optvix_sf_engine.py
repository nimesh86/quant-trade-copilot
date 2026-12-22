"""
Quant Studio Adapter: Opt+VIX Scale-Free CFG2 Backtest Engine
────────────────────────────────────────────────────────────
Thin adapter over the single-source-of-truth `optvix_sf_core.py`.
Reads 1m NIFTY spot, option_minute_candles / option_chain, and india_vix_1m
directly from PostgreSQL / TimescaleDB (VPS or SSH tunnel).

Key properties:
  - Fixed ATR-relative SL/Target (4.5x / 2.25x atr_5m, 2.0:1 R:R, clipped [40..120]/[20..65])
  - Trailing SL explicitly DISABLED (TRAILING_SL_ENABLED = False)
  - Hard cash affordability constraint + NSE freeze-qty slicing (27 lots/slice)
  - Exact NSE NIFTY F&O charges via CostCalculator (Kite flat ₹20/order/slice)
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import joblib
import numpy as np
import pandas as pd

import psycopg2
from dotenv import dotenv_values
from trading_engine.backtest_engine.scorecard import ScorecardGenerator
from trading_engine.quant_core.contracts import TradeRecord
from trading_engine.quant_core.costs import CostCalculator
from trading_engine.quant_core.strategies.optvix_sf_core import (
    ALL_OPTVIX_SF_FEATURES,
    DEFAULT_COOLDOWN_BARS,
    DEFAULT_MARGIN,
    DEFAULT_THRESHOLD,
    NIFTY_LOT_SIZE,
    NSE_FREEZE_LOTS,
    TRAILING_SL_ENABLED,
    compute_atr_barriers,
    compute_optvix_sf_features,
    evaluate_fixed_barrier_exit,
    make_3class_signals,
)

logger = logging.getLogger("optvix_sf_engine")
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
MODEL_CANDIDATES = [
    PROJECT_ROOT / "models" / "saved" / "xgboost_optvix_sf_NIFTY_cfg2_till20260630.joblib",
    PROJECT_ROOT / "self_engine" / "artifacts" / "xgboost_optvix_sf_NIFTY_cfg2_till20260630.joblib",
]

_CACHED_MODEL = None


def _load_model():
    global _CACHED_MODEL
    if _CACHED_MODEL is not None:
        return _CACHED_MODEL
    for p in MODEL_CANDIDATES:
        if p.exists():
            _CACHED_MODEL = joblib.load(p)
            logger.info(f"Loaded Opt+VIX-SF CFG2 model from {p}")
            return _CACHED_MODEL
    raise FileNotFoundError(f"Opt+VIX-SF model not found in: {[str(p) for p in MODEL_CANDIDATES]}")


def _get_db_connection():
    """Connect directly to PostgreSQL/TimescaleDB (works standalone on VPS and locally via tunnel)."""
    env_vals = dotenv_values(PROJECT_ROOT / ".env")
    raw_url = os.environ.get("DATABASE_URL") or env_vals.get("DATABASE_URL") or ""
    if raw_url:
        try:
            return psycopg2.connect(raw_url, connect_timeout=5)
        except Exception:
            pass
    from self_engine.data_loader import get_connection as _tunnel_conn
    return _tunnel_conn()


def _load_spot_and_options_from_db(date_from: str, date_to: str) -> Tuple[pd.DataFrame, Dict[Tuple, Tuple[float, str]]]:
    """Load 1m NIFTY spot, aggregated real option features, india_vix_1m, and option close lookup from TimescaleDB."""
    warmup_start = (pd.Timestamp(date_from) - pd.Timedelta(days=15)).strftime("%Y-%m-%d")
    ts_warm = f"{warmup_start} 09:15:00+05:30"
    ts_start = f"{date_from} 09:15:00+05:30"
    ts_end = f"{date_to} 15:29:59+05:30"

    conn = _get_db_connection()
    try:
        q_spot = """
            SELECT (timestamp AT TIME ZONE 'Asia/Kolkata') AS datetime_ist,
                   open, high, low, close, COALESCE(volume, 0) AS volume
            FROM minute_candles
            WHERE symbol = 'NIFTY'
              AND timestamp >= %s::timestamptz
              AND timestamp <= %s::timestamptz
            ORDER BY timestamp
        """
        spot_df = pd.read_sql(q_spot, conn, params=(ts_warm, ts_end))
        if spot_df.empty:
            return pd.DataFrame(), {}
        spot_df["datetime_ist"] = pd.to_datetime(spot_df["datetime_ist"]).dt.tz_localize(None)
        hm = spot_df["datetime_ist"].dt.strftime("%H:%M")
        spot_df = spot_df[(hm >= "09:15") & (hm <= "15:29")].drop_duplicates("datetime_ist").reset_index(drop=True)

        q_vix = """
            SELECT (timestamp AT TIME ZONE 'Asia/Kolkata') AS datetime_ist, close AS vix_close
            FROM india_vix_1m
            WHERE timestamp >= %s::timestamptz
              AND timestamp <= %s::timestamptz
            ORDER BY timestamp
        """
        vix_df = pd.read_sql(q_vix, conn, params=(ts_warm, ts_end))
        if not vix_df.empty:
            vix_df["datetime_ist"] = pd.to_datetime(vix_df["datetime_ist"]).dt.tz_localize(None)
            vix_df = vix_df.drop_duplicates("datetime_ist")

        # Load real 1m option bars (prefer option_minute_candles; fill gaps from option_chain if post-Dec-15)
        q_opt = """
            SELECT (timestamp AT TIME ZONE 'Asia/Kolkata') AS datetime_ist,
                   symbol, expiry, strike, option_type, close,
                   COALESCE(volume, 0)::double precision AS volume,
                   COALESCE(oi, 0)::double precision AS oi
            FROM option_minute_candles
            WHERE symbol LIKE 'NIFTY%%'
              AND timestamp >= %s::timestamptz
              AND timestamp <= %s::timestamptz
              AND close > 0
            ORDER BY timestamp
        """
        opt_df = pd.read_sql(q_opt, conn, params=(ts_warm, ts_end))
        if not opt_df.empty:
            opt_df["datetime_ist"] = pd.to_datetime(opt_df["datetime_ist"]).dt.tz_localize(None)
            opt_df = opt_df.drop_duplicates(subset=["datetime_ist", "strike", "option_type"], keep="last")

        # Fill any dates after max(option_minute_candles) from live option_chain
        max_omc_ts = opt_df["datetime_ist"].max() if not opt_df.empty else None
        end_dt = pd.Timestamp(f"{date_to} 15:29:00")
        if max_omc_ts is None or (end_dt - max_omc_ts) > pd.Timedelta(minutes=15):
            oc_start = (max_omc_ts + pd.Timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S+05:30") if max_omc_ts else ts_start
            q_oc = """
                SELECT (date_trunc('minute', timestamp) AT TIME ZONE 'Asia/Kolkata') AS datetime_ist,
                       FIRST(symbol, timestamp) AS symbol,
                       MIN(expiry) AS expiry,
                       strike,
                       option_type,
                       LAST(ltp, timestamp) AS close,
                       MAX(COALESCE(volume, 0))::double precision AS volume,
                       LAST(COALESCE(oi, 0), timestamp)::double precision AS oi
                FROM option_chain
                WHERE underlying = 'NIFTY'
                  AND timestamp >= %s::timestamptz
                  AND timestamp <= %s::timestamptz
                  AND ltp > 0
                GROUP BY 1, 4, 5
                ORDER BY 1
            """
            oc_df = pd.read_sql(q_oc, conn, params=(oc_start, ts_end))
            if not oc_df.empty:
                oc_df["datetime_ist"] = pd.to_datetime(oc_df["datetime_ist"]).dt.tz_localize(None)
                opt_df = pd.concat([opt_df, oc_df], ignore_index=True) if not opt_df.empty else oc_df
                opt_df = opt_df.drop_duplicates(subset=["datetime_ist", "strike", "option_type"], keep="last")
    finally:
        conn.close()

    if opt_df.empty:
        return pd.DataFrame(), {}

    # Build fast option lookup for execution: (ts, strike, opt_type) -> (close, symbol)
    eval_mask = opt_df["datetime_ist"] >= pd.Timestamp(f"{date_from} 09:15:00")
    ev_opt = opt_df.loc[eval_mask]
    opt_lookup = {
        (ts, float(st), str(ot)): (float(cl), str(sym))
        for ts, st, ot, cl, sym in zip(
            pd.to_datetime(ev_opt["datetime_ist"]).to_numpy(),
            ev_opt["strike"].to_numpy(dtype=float),
            ev_opt["option_type"].to_numpy(),
            ev_opt["close"].to_numpy(dtype=float),
            ev_opt["symbol"].to_numpy(),
        )
    }

    # Vectorized per-minute option-chain aggregation (strictly matching DuckDB SQL)
    spot_map = spot_df.set_index("datetime_ist")["close"]
    opt_df["atm_strike"] = np.round(opt_df["datetime_ist"].map(spot_map) / 50.0) * 50.0
    is_ce = opt_df["option_type"] == "CE"
    is_pe = opt_df["option_type"] == "PE"
    is_atm = opt_df["strike"] == opt_df["atm_strike"]

    opt_df["ce_oi"] = np.where(is_ce, opt_df["oi"], 0.0)
    opt_df["pe_oi"] = np.where(is_pe, opt_df["oi"], 0.0)
    opt_df["ce_vol"] = np.where(is_ce, opt_df["volume"], 0.0)
    opt_df["pe_vol"] = np.where(is_pe, opt_df["volume"], 0.0)
    opt_df["atm_ce_close"] = np.where(is_ce & is_atm, opt_df["close"], np.nan)
    opt_df["atm_pe_close"] = np.where(is_pe & is_atm, opt_df["close"], np.nan)
    opt_df["atm_ce_oi"] = np.where(is_ce & is_atm, opt_df["oi"], np.nan)
    opt_df["atm_pe_oi"] = np.where(is_pe & is_atm, opt_df["oi"], np.nan)
    opt_df["atm_ce_vol"] = np.where(is_ce & is_atm, opt_df["volume"], np.nan)
    opt_df["atm_pe_vol"] = np.where(is_pe & is_atm, opt_df["volume"], np.nan)

    # Call/Put wall strikes (strike with maximum OI per minute)
    ce_walls = (
        opt_df.loc[is_ce].sort_values(["datetime_ist", "oi"], ascending=[True, False])
        .drop_duplicates("datetime_ist")[["datetime_ist", "strike"]]
        .rename(columns={"strike": "call_wall_strike"})
    )
    pe_walls = (
        opt_df.loc[is_pe].sort_values(["datetime_ist", "oi"], ascending=[True, False])
        .drop_duplicates("datetime_ist")[["datetime_ist", "strike"]]
        .rename(columns={"strike": "put_wall_strike"})
    )

    agg = opt_df.groupby("datetime_ist", as_index=False).agg(
        expiry_date=("expiry", "min"),
        ce_oi_total=("ce_oi", "sum"),
        pe_oi_total=("pe_oi", "sum"),
        ce_vol_total=("ce_vol", "sum"),
        pe_vol_total=("pe_vol", "sum"),
        atm_ce_close=("atm_ce_close", "max"),
        atm_pe_close=("atm_pe_close", "max"),
        atm_ce_oi=("atm_ce_oi", "max"),
        atm_pe_oi=("atm_pe_oi", "max"),
        atm_ce_vol=("atm_ce_vol", "max"),
        atm_pe_vol=("atm_pe_vol", "max"),
    )
    agg = agg.merge(ce_walls, on="datetime_ist", how="left").merge(pe_walls, on="datetime_ist", how="left")

    merged = spot_df.merge(agg, on="datetime_ist", how="left")
    if not vix_df.empty:
        merged = merged.merge(vix_df, on="datetime_ist", how="left")
    else:
        merged["vix_close"] = 14.0
    return merged, opt_lookup


class OptVixSFBacktestEngine:
    """Quant Studio adapter for Opt+VIX Scale-Free CFG2 (Trailing SL Disabled)."""

    @classmethod
    def run(cls, params: Dict[str, Any]) -> Dict[str, Any]:
        date_from = str(params.get("dateFrom") or params.get("startDate") or "2026-07-01").strip()
        date_to = str(params.get("dateTo") or params.get("endDate") or "2026-12-15").strip()
        capital = float(params.get("capital") or 20000.0)
        threshold = float(params.get("threshold") or DEFAULT_THRESHOLD)
        sizing_mode = str(params.get("sizingMode") or params.get("sizing_mode") or "cap_50pct").strip().lower()
        slip_per_side = float(params.get("slippage_per_side") or 0.0)
        max_lots = int(params.get("max_lots") or 50)
        broker_rate = float(params.get("broker_per_order") or 20.0)

        merged, opt_lookup = _load_spot_and_options_from_db(date_from, date_to)
        if merged.empty or not opt_lookup:
            return ScorecardGenerator.generate([], [], capital, params)

        feat_df = compute_optvix_sf_features(merged)
        tgt_arr, sl_arr = compute_atr_barriers(feat_df["atr_5m"].to_numpy(dtype=float))
        feat_df["tb_tgt"] = tgt_arr
        feat_df["tb_sl"] = sl_arr

        eval_df = feat_df[
            (feat_df["datetime_ist"] >= pd.Timestamp(f"{date_from} 09:15:00"))
            & (feat_df["datetime_ist"] <= pd.Timestamp(f"{date_to} 15:29:00"))
            & feat_df["pcr_oi"].notna()
        ].reset_index(drop=True)

        if eval_df.empty:
            return ScorecardGenerator.generate([], [], capital, params)

        model = _load_model()
        probs = model.predict_proba(eval_df[ALL_OPTVIX_SF_FEATURES])
        signals = make_3class_signals(probs, threshold=threshold, margin=DEFAULT_MARGIN)

        closes = eval_df["close"].to_numpy(dtype=float)
        highs = eval_df["high"].to_numpy(dtype=float)
        lows = eval_df["low"].to_numpy(dtype=float)
        ts_pd = pd.to_datetime(eval_df["datetime_ist"])
        ts_arr = ts_pd.to_numpy()
        dates = eval_df["tdate"].to_numpy()
        hm = ts_pd.dt.strftime("%H:%M").to_numpy()
        tgts = eval_df["tb_tgt"].to_numpy(dtype=float)
        sls = eval_df["tb_sl"].to_numpy(dtype=float)
        n = len(eval_df)

        equity = capital
        next_free = 0
        trades: List[TradeRecord] = []
        equity_curve: List[Dict[str, Any]] = []

        for i in range(n - 1):
            sig = int(signals[i])
            if sig == 0 or i < next_free or hm[i] < "09:20" or hm[i] > "15:00" or dates[i + 1] != dates[i]:
                continue

            opt_type = "CE" if sig == 1 else "PE"
            spot_entry = closes[i]
            atm_strike = float(round(spot_entry / 50.0) * 50.0)
            q_entry = opt_lookup.get((ts_arr[i], atm_strike, opt_type))
            if not q_entry or q_entry[0] <= 2.0:
                continue

            opt_entry, contract_sym = q_entry
            eff_entry = opt_entry + slip_per_side
            cost_per_lot = eff_entry * NIFTY_LOT_SIZE
            affordable_lots = int(equity // cost_per_lot)
            if affordable_lots < 1:
                continue

            s_pts, t_pts = sls[i], tgts[i]
            est_opt_sl_pts = max(5.0, 0.50 * s_pts)
            risk_per_lot = est_opt_sl_pts * NIFTY_LOT_SIZE

            if "7" in sizing_mode and "risk" in sizing_mode:
                target_lots = max(1, int((equity * 0.07) // risk_per_lot))
            elif "10" in sizing_mode and "risk" in sizing_mode:
                target_lots = max(1, int((equity * 0.10) // risk_per_lot))
            elif "fixed" in sizing_mode:
                target_lots = 1
            elif "compounding_7pct" in sizing_mode:
                target_lots = max(1, int((equity * 0.07) // risk_per_lot))
            else:
                target_lots = max(1, int((equity * 0.50) // cost_per_lot))

            lots = min(max_lots, affordable_lots, target_lots)
            qty = lots * NIFTY_LOT_SIZE
            n_slices = (lots + NSE_FREEZE_LOTS - 1) // NSE_FREEZE_LOTS

            # Fixed SL/Target evaluation — TRAILING SL DISABLED
            exit_idx, reason = evaluate_fixed_barrier_exit(
                sig=sig,
                spot_entry=spot_entry,
                target_pts=t_pts,
                sl_pts=s_pts,
                entry_idx=i,
                highs=highs,
                lows=lows,
                dates=dates,
                hm=hm,
                eod_hhmm="15:15",
            )

            q_exit = opt_lookup.get((ts_arr[exit_idx], atm_strike, opt_type))
            if not q_exit:
                for back in range(exit_idx - 1, i - 1, -1):
                    if dates[back] != dates[i]:
                        break
                    q_b = opt_lookup.get((ts_arr[back], atm_strike, opt_type))
                    if q_b:
                        q_exit = q_b
                        break
            if not q_exit:
                continue

            eff_exit = max(0.05, q_exit[0] - slip_per_side)
            pts = eff_exit - eff_entry
            gross_pnl = pts * qty
            chg = CostCalculator.calculate_charges(
                entry_price=eff_entry,
                exit_price=eff_exit,
                units=qty,
                n_slices=n_slices,
                symbol="NIFTY",
                is_option=True,
                broker="kite",
                exchange="NSE",
                broker_per_slice=broker_rate,
                lots=lots,
                lot_size=NIFTY_LOT_SIZE,
            )
            net_pnl = gross_pnl - chg.total
            equity += net_pnl
            inv_cap = cost_per_lot * lots
            roi_pct = (net_pnl / inv_cap * 100.0) if inv_cap > 0 else 0.0

            prob_val = float(probs[i, sig])
            dt_entry = ts_pd.iloc[i]
            dt_exit = ts_pd.iloc[exit_idx]

            trades.append(
                TradeRecord(
                    id=f"OPTVIX-{len(trades)+1:04d}",
                    date=dt_entry.strftime("%Y-%m-%d"),
                    day=dt_entry.strftime("%A"),
                    symbol="NIFTY",
                    contract_symbol=contract_sym,
                    side="BULLISH" if sig == 1 else "BEARISH",
                    action="BUY_CE" if sig == 1 else "BUY_PE",
                    option_type=opt_type,
                    strike=atm_strike,
                    indicator="Opt+VIX Scale-Free CFG2",
                    probability=f"{prob_val*100:.1f}%",
                    entry_time=dt_entry.strftime("%H:%M:%S"),
                    entry_rate=round(eff_entry, 2),
                    exit_time=dt_exit.strftime("%H:%M:%S"),
                    exit_rate=round(eff_exit, 2),
                    exit_reason=reason,
                    points=round(pts, 2),
                    gross_pnl=round(gross_pnl, 2),
                    charges=round(chg.total, 2),
                    net_pnl=round(net_pnl, 2),
                    roi_pct=round(roi_pct, 2),
                    lots=lots,
                    units=qty,
                    charges_breakdown=chg,
                    metadata={
                        "trailing_sl_enabled": TRAILING_SL_ENABLED,
                        "spot_entry": round(spot_entry, 2),
                        "spot_target_pts": round(t_pts, 2),
                        "spot_sl_pts": round(s_pts, 2),
                        "p_call": round(float(probs[i, 1]), 4),
                        "p_put": round(float(probs[i, 2]), 4),
                        "threshold": threshold,
                        "n_slices": n_slices,
                    },
                )
            )
            equity_curve.append({"time": dt_exit.strftime("%Y-%m-%d %H:%M"), "equity": round(equity, 2), "pnl": round(net_pnl, 2)})
            next_free = exit_idx + DEFAULT_COOLDOWN_BARS

        params_out = dict(params)
        params_out["trailing_sl_enabled"] = TRAILING_SL_ENABLED
        params_out["strategy"] = "optvix_sf_cfg2"
        results = ScorecardGenerator.generate(
            trades=trades,
            equity_curve=equity_curve,
            initial_capital=capital,
            parameters=params_out,
        )

        # Attach recent spot candles for chart rendering
        sample_df = eval_df if len(eval_df) <= 1875 else eval_df.iloc[-1875:]
        results["spotCandles"] = [
            {
                "time": t.strftime("%Y-%m-%d %H:%M"),
                "open": float(o),
                "high": float(h),
                "low": float(l),
                "close": float(c),
                "volume": float(v),
            }
            for t, o, h, l, c, v in zip(
                pd.to_datetime(sample_df["datetime_ist"]),
                sample_df["open"],
                sample_df["high"],
                sample_df["low"],
                sample_df["close"],
                sample_df["volume"],
            )
        ]
        results["trailingSlEnabled"] = TRAILING_SL_ENABLED
        return results
