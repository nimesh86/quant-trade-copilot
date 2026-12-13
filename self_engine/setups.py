"""Causal 5-Setup Price-Action Detector (BOS, CHoCH, AMD Sweep, VWAP Pullback, ORB) + Meta-Labeling."""

from __future__ import annotations

from typing import List, Tuple

import numpy as np
import pandas as pd

from self_engine.features import FEATURE_COLUMNS, build_features

SETUP_FEATURE_COLUMNS: List[str] = FEATURE_COLUMNS + [
    "is_call_setup",
    "is_bos",
    "is_choch",
    "is_amd",
    "is_vwap_pb",
    "is_orb",
]


def detect_setups(df: pd.DataFrame) -> pd.DataFrame:
    """
    Build features and detect strictly causal candidate CALL/PUT setups on 1-min bars.
    Returns DataFrame of only candidate setup bars with setup metadata & features.
    """
    feat = build_features(df)
    c = feat["close"].to_numpy(dtype=float)
    o = feat["open"].to_numpy(dtype=float)
    h = feat["high"].to_numpy(dtype=float)
    l = feat["low"].to_numpy(dtype=float)
    ts = feat["timestamp"]
    hm = ts.dt.strftime("%H:%M").to_numpy()
    td = ts.dt.date

    ema9 = feat["close"].ewm(span=9, adjust=False).mean().to_numpy(dtype=float)
    ema20 = feat["close"].ewm(span=20, adjust=False).mean().to_numpy(dtype=float)
    ema50 = feat["close"].ewm(span=50, adjust=False).mean().to_numpy(dtype=float)

    prev_c = np.roll(c, 1)
    prev_c[0] = c[0]

    # Causal rolling swing highs/lows (shifted by 1 so current bar breaks PRIOR structure)
    hi_15 = feat["high"].rolling(15, min_periods=15).max().shift(1).to_numpy(dtype=float)
    lo_15 = feat["low"].rolling(15, min_periods=15).min().shift(1).to_numpy(dtype=float)
    hi_10 = feat["high"].rolling(10, min_periods=10).max().shift(1).to_numpy(dtype=float)
    lo_10 = feat["low"].rolling(10, min_periods=10).min().shift(1).to_numpy(dtype=float)
    hi_20 = feat["high"].rolling(20, min_periods=20).max().shift(1).to_numpy(dtype=float)
    lo_20 = feat["low"].rolling(20, min_periods=20).min().shift(1).to_numpy(dtype=float)

    body = np.abs(c - o)
    rng = np.maximum(h - l, 1e-6)
    body_rat = body / rng
    upper_wick = (h - np.maximum(o, c)) / rng
    lower_wick = (np.minimum(o, c) - l) / rng

    # Causal VWAP
    vol = feat["volume"].astype(float).replace(0.0, 1.0)
    tp = (feat["high"] + feat["low"] + feat["close"]) / 3.0
    vwap = ((tp * vol).groupby(td).cumsum() / vol.groupby(td).cumsum()).to_numpy(dtype=float)

    # Causal ORB (09:15..09:29)
    hhmm = (ts.dt.hour * 100 + ts.dt.minute).to_numpy()
    in_orb = hhmm < 930
    orb_hi = feat["high"].where(in_orb).groupby(td).cummax().groupby(td).ffill().to_numpy(dtype=float)
    orb_lo = feat["low"].where(in_orb).groupby(td).cummin().groupby(td).ffill().to_numpy(dtype=float)

    in_window = (hm >= "09:20") & (hm <= "15:00")

    # 1. BOS (Break of Structure in trend direction)
    bos_call = in_window & (ema20 >= ema50) & (c > hi_15) & (prev_c <= hi_15) & (c > o)
    bos_put = in_window & (ema20 <= ema50) & (c < lo_15) & (prev_c >= lo_15) & (c < o)

    # 2. CHoCH (Change of Character reversal against prior EMA20/50 trend)
    choch_call = in_window & (ema20 < ema50) & (c > hi_10) & (prev_c <= hi_10) & (c > o) & (body_rat >= 0.45)
    choch_put = in_window & (ema20 > ema50) & (c < lo_10) & (prev_c >= lo_10) & (c < o) & (body_rat >= 0.45)

    # 3. AMD / Liquidity Sweep (stop-hunt wick rejection & reclaim)
    amd_call = in_window & (l < lo_20) & (c > lo_20) & (lower_wick >= 0.40) & (c >= o)
    amd_put = in_window & (h > hi_20) & (c < hi_20) & (upper_wick >= 0.40) & (c <= o)

    # 4. VWAP / EMA Ribbon Pullback in trend
    vwap_pb_call = in_window & (ema9 > ema20) & ((l <= ema20) | (l <= vwap)) & (c > ema9) & (c > o)
    vwap_pb_put = in_window & (ema9 < ema20) & ((h >= ema20) | (h >= vwap)) & (c < ema9) & (c < o)

    # 5. ORB 15-min Breakout
    orb_call = in_window & (~in_orb) & (c > orb_hi) & (prev_c <= orb_hi) & (c > o)
    orb_put = in_window & (~in_orb) & (c < orb_lo) & (prev_c >= orb_lo) & (c < o)

    call_any = bos_call | choch_call | amd_call | vwap_pb_call | orb_call
    put_any = bos_put | choch_put | amd_put | vwap_pb_put | orb_put

    # Skip rare conflicting bars where both CALL and PUT fire on same candle
    valid_setup = call_any ^ put_any
    idxs = np.where(valid_setup)[0]

    out = feat.iloc[idxs].copy().reset_index(drop=True)
    out["bar_idx"] = idxs
    out["setup_dir"] = np.where(call_any[idxs], 1, 2)  # 1=CALL, 2=PUT
    out["is_call_setup"] = (out["setup_dir"] == 1).astype(float)
    out["is_bos"] = (bos_call[idxs] | bos_put[idxs]).astype(float)
    out["is_choch"] = (choch_call[idxs] | choch_put[idxs]).astype(float)
    out["is_amd"] = (amd_call[idxs] | amd_put[idxs]).astype(float)
    out["is_vwap_pb"] = (vwap_pb_call[idxs] | vwap_pb_put[idxs]).astype(float)
    out["is_orb"] = (orb_call[idxs] | orb_put[idxs]).astype(float)

    names = []
    for k in range(len(out)):
        tags = []
        if out["is_bos"].iloc[k]: tags.append("BOS")
        if out["is_choch"].iloc[k]: tags.append("CHoCH")
        if out["is_amd"].iloc[k]: tags.append("AMD")
        if out["is_vwap_pb"].iloc[k]: tags.append("VWAP_PB")
        if out["is_orb"].iloc[k]: tags.append("ORB")
        names.append("+".join(tags))
    out["setup_name"] = names
    return out


def label_setups(
    full_df: pd.DataFrame,
    setups_df: pd.DataFrame,
    horizon: int = 35,
    target_pts: float = 30.0,
    sl_pts: float = 25.0,
) -> Tuple[pd.Series, pd.Series]:
    """
    Binary Meta-Label for each candidate setup bar:
      1 = setup hits +target_pts in setup_dir BEFORE hitting -sl_pts within horizon bars (same day)
      0 = SL hit first (or timeout/chop)
    Returns (meta_labels, label_end_ts).
    """
    close = full_df["close"].to_numpy(dtype=float)
    high = full_df["high"].to_numpy(dtype=float)
    low = full_df["low"].to_numpy(dtype=float)
    ts_arr = full_df["timestamp"].to_numpy()
    dates = full_df["timestamp"].dt.date.to_numpy()
    n = len(full_df)

    bar_idxs = setups_df["bar_idx"].to_numpy(dtype=int)
    dirs = setups_df["setup_dir"].to_numpy(dtype=int)

    y = np.zeros(len(setups_df), dtype=int)
    end_ts = ts_arr[bar_idxs].copy()

    for m, (i, d) in enumerate(zip(bar_idxs, dirs)):
        if i >= n - 1 or dates[i + 1] != dates[i]:
            y[m] = -1
            continue
        end_i = min(n, i + 1 + horizon)
        c0 = close[i]
        last_j = i + 1
        win = 0
        for j in range(i + 1, end_i):
            if dates[j] != dates[i]:
                break
            last_j = j
            if d == 1:
                if low[j] <= c0 - sl_pts:
                    win = 0
                    break
                if high[j] >= c0 + target_pts:
                    win = 1
                    break
            else:
                if high[j] >= c0 + sl_pts:
                    win = 0
                    break
                if low[j] <= c0 - target_pts:
                    win = 1
                    break
        y[m] = win
        end_ts[m] = ts_arr[last_j]

    return pd.Series(y, index=setups_df.index, name="meta_label"), pd.Series(end_ts, index=setups_df.index, name="label_end_ts")
