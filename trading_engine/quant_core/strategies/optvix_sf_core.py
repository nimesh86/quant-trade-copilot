"""
Opt+VIX Scale-Free CFG2 Core (Single Source of Truth)
──────────────────────────────────────────────────────
Shared identically by Quant Studio backtest, Paper, and Live engines.

Validated Model: xgboost_optvix_sf_NIFTY_cfg2_till20260630.joblib
  - Trained on: 2025-06-19 -> 2026-06-30 (real 1m NIFTY spot + options_1m + india_vix_1m)
  - Objective : 3-class multi:softprob (0=CHOP, 1=CALL, 2=PUT)
  - Features  : 63 strictly scale-free ratio/change features (44 spot + 19 option/VIX)
  - Barriers  : Fixed ATR-relative (Target = 4.5x atr_5m [40..120], SL = 2.25x atr_5m [20..65], 2.0:1 R:R)
  - Max Hold  : 90 minutes (or 15:15 IST EOD exit)
  - Trailing SL: DISABLED (TRAILING_SL_ENABLED = False)
"""

from __future__ import annotations

from typing import Dict, List, Tuple

import numpy as np
import pandas as pd

CFG2_BARRIERS: Dict[str, float] = {
    "horizon": 90,
    "t_mult": 4.5,
    "s_mult": 2.25,
    "t_clip_min": 40.0,
    "t_clip_max": 120.0,
    "s_clip_min": 20.0,
    "s_clip_max": 65.0,
}

# Explicitly disabled per user requirement
TRAILING_SL_ENABLED: bool = False
DEFAULT_THRESHOLD: float = 0.42
DEFAULT_MARGIN: float = 0.05
DEFAULT_COOLDOWN_BARS: int = 5
NIFTY_LOT_SIZE: int = 65
NSE_FREEZE_LOTS: int = 27  # 27 * 65 = 1,755 qty per slice

SPOT_SF_FEATURES: List[str] = [
    "rsi", "vwap_dist", "bollinger_width", "volume_ratio",
    "stoch_rsi_k", "stoch_rsi_d", "williams_r", "roc_10", "roc_20",
    "adx", "di_plus", "di_minus", "cci", "ema9_20_cross", "ema20_50_cross",
    "close_above_sma200", "close_vs_ema50_pct", "weekly_trend_slope",
    "pullback_in_uptrend", "atr_pct", "bollinger_pct", "returns_1m",
    "volatility_20", "volatility_60", "vol_regime", "candle_body_pct",
    "upper_shadow_pct", "lower_shadow_pct", "rsi_5m", "rsi_15m",
    "minutes_since_open", "session_progress", "day_of_week",
    "is_first_hour", "is_last_hour", "volume_change", "cum_volume_delta_20",
    "mfi", "days_to_expiry",
    "ema9_dist_pct", "ema20_dist_pct", "macd_pct", "macd_hist_pct",
    "atr_ratio_1m_5m",
]

OPT_SF_FEATURES: List[str] = [
    "pcr_oi", "pcr_vol", "oi_imbalance", "vol_imbalance",
    "call_wall_dist_pct", "put_wall_dist_pct",
    "straddle_pct", "atm_ce_vol_to_oi", "atm_pe_vol_to_oi",
    "pcr_oi_chg_5m", "pcr_oi_chg_15m", "pcr_vol_chg_5m",
    "straddle_chg_5m", "straddle_chg_15m",
    "ce_oi_chg_15m_pct", "pe_oi_chg_15m_pct",
    "vix_chg_5m", "vix_chg_15m", "vix_rel_60m",
]

ALL_OPTVIX_SF_FEATURES: List[str] = SPOT_SF_FEATURES + OPT_SF_FEATURES


def _compute_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / (avg_loss + 1e-9)
    return 100.0 - (100.0 / (1.0 + rs))


def _compute_atr(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    prev_close = close.shift(1)
    tr = pd.concat([high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()


def _compute_adx(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14):
    up_move = high.diff()
    down_move = -low.diff()
    pos_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    neg_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
    atr = _compute_atr(high, low, close, period)
    pos_dm_s = pd.Series(pos_dm, index=close.index).ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    neg_dm_s = pd.Series(neg_dm, index=close.index).ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    di_plus = 100.0 * (pos_dm_s / (atr + 1e-9))
    di_minus = 100.0 * (neg_dm_s / (atr + 1e-9))
    dx = 100.0 * ((di_plus - di_minus).abs() / (di_plus + di_minus + 1e-9))
    adx = dx.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    return adx, di_plus, di_minus


def compute_optvix_sf_features(df: pd.DataFrame) -> pd.DataFrame:
    """Compute all 63 strictly causal scale-free spot + option + VIX features.

    Expected input columns:
      - datetime_ist (naive IST timestamp), open, high, low, close, volume
      - expiry_date (optional), ce_oi_total, pe_oi_total, ce_vol_total, pe_vol_total
      - call_wall_strike, put_wall_strike, atm_ce_close, atm_pe_close
      - atm_ce_oi, atm_pe_oi, atm_ce_vol, atm_pe_vol, vix_close
    """
    data = df.copy()
    close = data["close"].astype(float)
    safe_close = close.replace(0.0, np.nan)
    high = data["high"].astype(float)
    low = data["low"].astype(float)
    open_p = data["open"].astype(float)
    vol = data["volume"].astype(float).replace(0, 100.0)
    dt = pd.to_datetime(data["datetime_ist"])
    tdate = dt.dt.date
    data["tdate"] = tdate

    # ── Spot scale-free features (44) ─────────────────────────────────────────
    data["rsi"] = _compute_rsi(close, 14).fillna(50.0)
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    macd = (ema12 - ema26).fillna(0.0)
    macd_sig = macd.ewm(span=9, adjust=False).mean().fillna(0.0)
    macd_hist = (macd - macd_sig).fillna(0.0)

    ema9 = close.ewm(span=9, adjust=False).mean()
    ema20 = close.ewm(span=20, adjust=False).mean()
    ema50 = close.ewm(span=50, adjust=False).mean()
    sma200 = close.rolling(200, min_periods=10).mean().fillna(ema50)

    hlc3 = (high + low + close) / 3.0
    cum_pv = (hlc3 * vol).groupby(tdate).cumsum()
    cum_vol = vol.groupby(tdate).cumsum().replace(0, 1.0)
    vwap = cum_pv / cum_vol
    data["vwap_dist"] = ((close - vwap) / vwap).fillna(0.0)

    sma20 = close.rolling(20, min_periods=5).mean().fillna(close)
    std20 = close.rolling(20, min_periods=5).std().fillna(10.0)
    bb_up = sma20 + 2.0 * std20
    bb_lo = sma20 - 2.0 * std20
    bb_rng = (bb_up - bb_lo).replace(0, 1.0)
    data["bollinger_width"] = (bb_rng / sma20).fillna(0.01)
    data["bollinger_pct"] = ((close - bb_lo) / bb_rng).clip(0.0, 1.0).fillna(0.5)

    atr = _compute_atr(high, low, close, 14).fillna(15.0)
    atr_5m = _compute_atr(high, low, close, 70).fillna(15.0)
    data["atr_5m"] = atr_5m
    data["atr_pct"] = (atr / safe_close).fillna(0.005)
    data["atr_ratio_1m_5m"] = (atr / atr_5m.replace(0, np.nan)).fillna(1.0).clip(0.2, 5.0)

    vol_sma20 = vol.rolling(20, min_periods=1).mean().fillna(vol)
    data["volume_ratio"] = (vol / vol_sma20).fillna(1.0)
    data["volume_change"] = vol.pct_change(1).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    data["cum_volume_delta_20"] = data["volume_change"].rolling(20, min_periods=1).sum().fillna(0.0)

    rsi_s = data["rsi"]
    min_r = rsi_s.rolling(14, min_periods=3).min()
    max_r = rsi_s.rolling(14, min_periods=3).max()
    data["stoch_rsi_k"] = (100.0 * (rsi_s - min_r) / (max_r - min_r + 1e-9)).fillna(50.0)
    data["stoch_rsi_d"] = data["stoch_rsi_k"].rolling(3, min_periods=1).mean().fillna(50.0)

    h14 = high.rolling(14, min_periods=3).max()
    l14 = low.rolling(14, min_periods=3).min()
    data["williams_r"] = (-100.0 * (h14 - close) / (h14 - l14 + 1e-9)).fillna(-50.0)
    data["roc_10"] = (close.pct_change(10) * 100.0).fillna(0.0)
    data["roc_20"] = (close.pct_change(20) * 100.0).fillna(0.0)

    adx_s, di_p, di_m = _compute_adx(high, low, close, 14)
    data["adx"] = adx_s.fillna(20.0)
    data["di_plus"] = di_p.fillna(20.0)
    data["di_minus"] = di_m.fillna(20.0)

    mad = (hlc3 - sma20).abs().rolling(20, min_periods=5).mean().replace(0, 1.0)
    data["cci"] = ((hlc3 - sma20) / (0.015 * mad)).fillna(0.0)

    data["ema9_20_cross"] = ((ema9 - ema20) / safe_close).fillna(0.0)
    data["ema20_50_cross"] = ((ema20 - ema50) / safe_close).fillna(0.0)
    data["close_above_sma200"] = (close > sma200).astype(int)
    data["close_vs_ema50_pct"] = ((close - ema50) / ema50.replace(0, 1.0)).fillna(0.0)
    data["ema9_dist_pct"] = ((close - ema9) / safe_close * 100.0).fillna(0.0)
    data["ema20_dist_pct"] = ((close - ema20) / safe_close * 100.0).fillna(0.0)
    data["macd_pct"] = (macd / safe_close * 100.0).fillna(0.0)
    data["macd_hist_pct"] = (macd_hist / safe_close * 100.0).fillna(0.0)
    data["weekly_trend_slope"] = close.pct_change(300).fillna(0.0)

    uptrend = (close > ema50) & (ema20 > ema50)
    data["pullback_in_uptrend"] = (uptrend & (close < open_p)).astype(int)

    data["returns_1m"] = close.pct_change(1).fillna(0.0)
    data["volatility_20"] = data["returns_1m"].rolling(20, min_periods=3).std().fillna(0.001)
    data["volatility_60"] = data["returns_1m"].rolling(60, min_periods=5).std().fillna(data["volatility_20"])
    data["vol_regime"] = (data["volatility_20"] / data["volatility_60"].replace(0, 1.0)).fillna(1.0)

    c_rng = (high - low).replace(0, 1.0)
    data["candle_body_pct"] = ((close - open_p).abs() / c_rng).clip(0.0, 1.0)
    data["upper_shadow_pct"] = ((high - np.maximum(open_p, close)) / c_rng).clip(0.0, 1.0)
    data["lower_shadow_pct"] = ((np.minimum(open_p, close) - low) / c_rng).clip(0.0, 1.0)

    data["rsi_5m"] = _compute_rsi(close, 70).fillna(50.0)
    data["rsi_15m"] = _compute_rsi(close, 210).fillna(50.0)

    m_since_open = ((dt.dt.hour - 9) * 60 + (dt.dt.minute - 15)).clip(lower=0)
    data["minutes_since_open"] = m_since_open.astype(float)
    data["session_progress"] = (m_since_open / 375.0).clip(upper=1.0)
    data["day_of_week"] = dt.dt.weekday.astype(int)
    data["is_first_hour"] = (m_since_open < 60).astype(int)
    data["is_last_hour"] = (m_since_open >= 315).astype(int)

    raw_money = hlc3 * vol
    pos_flow = pd.Series(np.where(hlc3 > hlc3.shift(1), raw_money, 0.0), index=data.index).rolling(14, min_periods=1).sum()
    neg_flow = pd.Series(np.where(hlc3 < hlc3.shift(1), raw_money, 0.0), index=data.index).rolling(14, min_periods=1).sum()
    data["mfi"] = (100.0 - (100.0 / (1.0 + pos_flow / (neg_flow + 1e-9)))).fillna(50.0)

    if "expiry_date" in data.columns and data["expiry_date"].notna().any():
        exp_dt = pd.to_datetime(data["expiry_date"])
        dte = (exp_dt.dt.normalize() - dt.dt.normalize()).dt.days
        data["days_to_expiry"] = dte.fillna((3 - dt.dt.weekday) % 7).clip(lower=0, upper=10).astype(int)
    else:
        data["days_to_expiry"] = ((3 - dt.dt.weekday) % 7).astype(int)

    # ── Option-chain & relative VIX features (19) ─────────────────────────────
    eps = 1e-6
    data["pcr_oi"] = data["pe_oi_total"] / (data["ce_oi_total"] + eps)
    data["pcr_vol"] = data["pe_vol_total"] / (data["ce_vol_total"] + eps)
    data["oi_imbalance"] = (data["pe_oi_total"] - data["ce_oi_total"]) / (data["pe_oi_total"] + data["ce_oi_total"] + eps)
    data["vol_imbalance"] = (data["pe_vol_total"] - data["ce_vol_total"]) / (data["pe_vol_total"] + data["ce_vol_total"] + eps)
    data["call_wall_dist_pct"] = (data["call_wall_strike"] - close) / safe_close * 100.0
    data["put_wall_dist_pct"] = (close - data["put_wall_strike"]) / safe_close * 100.0
    straddle = data["atm_ce_close"] + data["atm_pe_close"]
    data["straddle_pct"] = straddle / safe_close * 100.0
    data["atm_ce_vol_to_oi"] = data["atm_ce_vol"] / (data["atm_ce_oi"] + eps)
    data["atm_pe_vol_to_oi"] = data["atm_pe_vol"] / (data["atm_pe_oi"] + eps)

    data["pcr_oi_chg_5m"] = data.groupby("tdate")["pcr_oi"].diff(5)
    data["pcr_oi_chg_15m"] = data.groupby("tdate")["pcr_oi"].diff(15)
    data["pcr_vol_chg_5m"] = data.groupby("tdate")["pcr_vol"].diff(5)
    data["straddle_chg_5m"] = data.groupby("tdate")["straddle_pct"].diff(5)
    data["straddle_chg_15m"] = data.groupby("tdate")["straddle_pct"].diff(15)
    data["ce_oi_chg_15m_pct"] = data.groupby("tdate")["ce_oi_total"].pct_change(15)
    data["pe_oi_chg_15m_pct"] = data.groupby("tdate")["pe_oi_total"].pct_change(15)

    vix = data["vix_close"].astype(float).ffill()
    data["vix_close"] = vix
    data["vix_chg_5m"] = data.groupby("tdate")["vix_close"].pct_change(5)
    data["vix_chg_15m"] = data.groupby("tdate")["vix_close"].pct_change(15)
    vix_sma60 = data.groupby("tdate")["vix_close"].transform(lambda s: s.rolling(60, min_periods=5).mean())
    data["vix_rel_60m"] = vix / (vix_sma60 + eps) - 1.0

    data[ALL_OPTVIX_SF_FEATURES] = (
        data[ALL_OPTVIX_SF_FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    )
    return data


def compute_atr_barriers(atr_5m: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Return validated fixed spot (target_pts, sl_pts) arrays — NO trailing SL."""
    t_pts = np.clip(
        CFG2_BARRIERS["t_mult"] * atr_5m,
        CFG2_BARRIERS["t_clip_min"],
        CFG2_BARRIERS["t_clip_max"],
    )
    s_pts = np.clip(
        CFG2_BARRIERS["s_mult"] * atr_5m,
        CFG2_BARRIERS["s_clip_min"],
        CFG2_BARRIERS["s_clip_max"],
    )
    return t_pts, s_pts


def make_3class_signals(
    probs: np.ndarray,
    threshold: float = DEFAULT_THRESHOLD,
    margin: float = DEFAULT_MARGIN,
) -> np.ndarray:
    """Return signal array: 0=SKIP, 1=CALL, 2=PUT."""
    p_c, p_p = probs[:, 1], probs[:, 2]
    sig = np.zeros(len(probs), dtype=int)
    sig[(p_c >= threshold) & (p_c > p_p + margin)] = 1
    sig[(p_p >= threshold) & (p_p > p_c + margin)] = 2
    return sig


def evaluate_fixed_barrier_exit(
    sig: int,
    spot_entry: float,
    target_pts: float,
    sl_pts: float,
    entry_idx: int,
    highs: np.ndarray,
    lows: np.ndarray,
    dates: np.ndarray,
    hm: np.ndarray,
    eod_hhmm: str = "15:15",
) -> Tuple[int, str]:
    """Strictly causal fixed SL/Target evaluation (conservative SL-first, NO trailing SL)."""
    n = len(highs)
    exit_idx = entry_idx + 1
    reason = "EOD"
    for j in range(entry_idx + 1, n):
        if dates[j] != dates[entry_idx]:
            exit_idx = j - 1
            reason = "EOD"
            break
        hi, lo = highs[j], lows[j]
        if sig == 1:
            if lo <= spot_entry - sl_pts:
                return j, "SL"
            if hi >= spot_entry + target_pts:
                return j, "TARGET"
        else:
            if hi >= spot_entry + sl_pts:
                return j, "SL"
            if lo <= spot_entry - target_pts:
                return j, "TARGET"
        if hm[j] >= eod_hhmm:
            return j, "TIME_EXIT"
        exit_idx = j
    return exit_idx, reason


def evaluate_optvix_sf_live_signal(
    merged_df: pd.DataFrame,
    model,
    threshold: float = DEFAULT_THRESHOLD,
    margin: float = DEFAULT_MARGIN,
) -> Dict:
    """Single-source-of-truth live/paper signal evaluator matching BacktestEngine identically.

    Returns dict with keys:
      action ('BUY_CE', 'BUY_PE', or 'HOLD'), direction ('CALL'/'PUT'/None),
      sig (0/1/2), p_call, p_put, spot_price, target_pts, sl_pts,
      spot_target, spot_sl, trailing_sl_enabled (always False), max_hold_minutes (90).
    """
    if merged_df.empty or model is None or len(merged_df) < 30:
        return {"action": "HOLD", "sig": 0, "trailing_sl_enabled": TRAILING_SL_ENABLED}

    feat_df = compute_optvix_sf_features(merged_df)
    last_row = feat_df.iloc[-1:]
    if "pcr_oi" not in last_row or pd.isna(last_row["pcr_oi"].iloc[0]):
        return {"action": "HOLD", "sig": 0, "trailing_sl_enabled": TRAILING_SL_ENABLED}

    probs = model.predict_proba(last_row[ALL_OPTVIX_SF_FEATURES])
    sig = int(make_3class_signals(probs, threshold=threshold, margin=margin)[0])
    spot_px = float(last_row["close"].iloc[0])
    atr5 = float(last_row["atr_5m"].iloc[0])
    t_arr, s_arr = compute_atr_barriers(np.array([atr5], dtype=float))
    t_pts, s_pts = float(t_arr[0]), float(s_arr[0])

    if sig == 1:
        action, direction = "BUY_CE", "CALL"
        spot_tgt, spot_sl = spot_px + t_pts, spot_px - s_pts
    elif sig == 2:
        action, direction = "BUY_PE", "PUT"
        spot_tgt, spot_sl = spot_px - t_pts, spot_px + s_pts
    else:
        action, direction = "HOLD", None
        spot_tgt, spot_sl = None, None

    return {
        "action": action,
        "direction": direction,
        "sig": sig,
        "p_call": round(float(probs[0, 1]), 4),
        "p_put": round(float(probs[0, 2]), 4),
        "spot_price": round(spot_px, 2),
        "target_pts": round(t_pts, 2),
        "sl_pts": round(s_pts, 2),
        "spot_target": round(spot_tgt, 2) if spot_tgt is not None else None,
        "spot_sl": round(spot_sl, 2) if spot_sl is not None else None,
        "trailing_sl_enabled": TRAILING_SL_ENABLED,
        "max_hold_minutes": int(CFG2_BARRIERS["horizon"]),
        "threshold": threshold,
        "margin": margin,
    }
