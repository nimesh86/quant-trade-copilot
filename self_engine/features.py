"""Leak-free 1-minute feature engineering and forward-horizon labeling."""

from __future__ import annotations

from typing import List, Tuple

import numpy as np
import pandas as pd

FEATURE_COLUMNS: List[str] = [
    "ret_1",
    "ret_3",
    "ret_5",
    "ret_15",
    "ema9_dist_pct",
    "ema20_dist_pct",
    "ema50_dist_pct",
    "ema9_20_spread_pct",
    "ema20_50_spread_pct",
    "ema9_slope_3",
    "ema20_slope_5",
    "rsi_14",
    "macd_line_pct",
    "macd_hist_pct",
    "atr_14_pct",
    "adx_14",
    "plus_di",
    "minus_di",
    "body_ratio",
    "upper_wick_ratio",
    "lower_wick_ratio",
    "range_pct",
    "dist_day_open_pct",
    "pos_in_day_range",
    "dist_high_20_pct",
    "dist_low_20_pct",
    "minute_of_day",
    "vwap_dist_pct",
    "ema_5m_dist_pct",
    "ema_15m_dist_pct",
    "ema_60m_dist_pct",
    "rsi_5m",
    "rsi_15m",
    "rsi_slope_3",
    "adx_slope_5",
    "dist_day_high_pct",
    "dist_day_low_pct",
    "chop_14",
    "range_to_atr",
    "consec_dir_bars",
    "vol_ratio_20",
    "bb_width_20",
    "bb_pos_20",
    "dist_swing_high_60_pct",
    "dist_swing_low_60_pct",
    "ema_align_score",
    "orb_15m_pos",
    "supertrend_5m_dir",
]


def _compute_rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi.fillna(50.0)


def _compute_adx(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> Tuple[pd.Series, pd.Series, pd.Series]:
    prev_close = close.shift(1)
    tr = pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    up_move = high.diff()
    down_move = -low.diff()
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

    atr = tr.ewm(alpha=1.0 / period, adjust=False).mean().replace(0.0, np.nan)
    plus_di = 100.0 * pd.Series(plus_dm, index=close.index).ewm(alpha=1.0 / period, adjust=False).mean() / atr
    minus_di = 100.0 * pd.Series(minus_dm, index=close.index).ewm(alpha=1.0 / period, adjust=False).mean() / atr
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
    adx = dx.ewm(alpha=1.0 / period, adjust=False).mean()
    return adx.fillna(20.0), plus_di.fillna(20.0), minus_di.fillna(20.0)


def build_features(df: pd.DataFrame) -> pd.DataFrame:
    """Compute leak-free technical & intraday context features from 1-min OHLCV."""
    out = df.copy()
    close = out["close"].astype(float)
    high = out["high"].astype(float)
    low = out["low"].astype(float)
    open_ = out["open"].astype(float)
    safe_close = close.replace(0.0, np.nan)

    out["ret_1"] = close.pct_change(1).fillna(0.0) * 100.0
    out["ret_3"] = close.pct_change(3).fillna(0.0) * 100.0
    out["ret_5"] = close.pct_change(5).fillna(0.0) * 100.0
    out["ret_15"] = close.pct_change(15).fillna(0.0) * 100.0

    ema9 = close.ewm(span=9, adjust=False).mean()
    ema20 = close.ewm(span=20, adjust=False).mean()
    ema50 = close.ewm(span=50, adjust=False).mean()

    out["ema9_dist_pct"] = ((close - ema9) / safe_close) * 100.0
    out["ema20_dist_pct"] = ((close - ema20) / safe_close) * 100.0
    out["ema50_dist_pct"] = ((close - ema50) / safe_close) * 100.0
    out["ema9_20_spread_pct"] = ((ema9 - ema20) / safe_close) * 100.0
    out["ema20_50_spread_pct"] = ((ema20 - ema50) / safe_close) * 100.0
    out["ema9_slope_3"] = (ema9.diff(3) / safe_close).fillna(0.0) * 100.0
    out["ema20_slope_5"] = (ema20.diff(5) / safe_close).fillna(0.0) * 100.0

    out["rsi_14"] = _compute_rsi(close, 14)

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    macd_line = ema12 - ema26
    macd_sig = macd_line.ewm(span=9, adjust=False).mean()
    out["macd_line_pct"] = (macd_line / safe_close) * 100.0
    out["macd_hist_pct"] = ((macd_line - macd_sig) / safe_close) * 100.0

    prev_close = close.shift(1)
    tr = pd.concat([high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
    atr14 = tr.ewm(alpha=1.0 / 14.0, adjust=False).mean()
    out["atr_14_pct"] = (atr14 / safe_close) * 100.0

    adx, plus_di, minus_di = _compute_adx(high, low, close, 14)
    out["adx_14"] = adx
    out["plus_di"] = plus_di
    out["minus_di"] = minus_di

    rng = (high - low).replace(0.0, np.nan)
    out["body_ratio"] = ((close - open_) / rng).fillna(0.0)
    out["upper_wick_ratio"] = ((high - np.maximum(open_, close)) / rng).fillna(0.0)
    out["lower_wick_ratio"] = ((np.minimum(open_, close) - low) / rng).fillna(0.0)
    out["range_pct"] = ((high - low) / safe_close) * 100.0

    # Intraday session context (no future leakage)
    trade_date = out["timestamp"].dt.date
    day_open = open_.groupby(trade_date).transform("first")
    day_high = high.groupby(trade_date).cummax()
    day_low = low.groupby(trade_date).cummin()
    day_rng = (day_high - day_low).replace(0.0, np.nan)

    out["dist_day_open_pct"] = ((close - day_open) / day_open.replace(0.0, np.nan)).fillna(0.0) * 100.0
    out["pos_in_day_range"] = ((close - day_low) / day_rng).fillna(0.5)

    roll_high_20 = high.rolling(20, min_periods=1).max()
    roll_low_20 = low.rolling(20, min_periods=1).min()
    out["dist_high_20_pct"] = ((close - roll_high_20) / safe_close) * 100.0
    out["dist_low_20_pct"] = ((close - roll_low_20) / safe_close) * 100.0

    out["minute_of_day"] = out["timestamp"].dt.hour * 60 + out["timestamp"].dt.minute

    vol = out["volume"].astype(float).replace(0.0, 1.0)
    tp = (high + low + close) / 3.0
    vwap = (tp * vol).groupby(trade_date).cumsum() / vol.groupby(trade_date).cumsum()
    out["vwap_dist_pct"] = ((close - vwap) / safe_close) * 100.0
    out["ema_5m_dist_pct"] = ((close - close.ewm(span=45, adjust=False).mean()) / safe_close) * 100.0
    out["ema_15m_dist_pct"] = ((close - close.ewm(span=135, adjust=False).mean()) / safe_close) * 100.0
    out["ema_60m_dist_pct"] = ((close - close.ewm(span=300, adjust=False).mean()) / safe_close) * 100.0
    out["rsi_5m"] = _compute_rsi(close, 70)
    out["rsi_15m"] = _compute_rsi(close, 210)
    out["rsi_slope_3"] = out["rsi_14"].diff(3).fillna(0.0)
    out["adx_slope_5"] = out["adx_14"].diff(5).fillna(0.0)
    out["dist_day_high_pct"] = ((close - day_high) / safe_close) * 100.0
    out["dist_day_low_pct"] = ((close - day_low) / safe_close) * 100.0

    sum_tr14 = tr.rolling(14, min_periods=14).sum()
    rng14 = (high.rolling(14, min_periods=14).max() - low.rolling(14, min_periods=14).min()).replace(0.0, np.nan)
    out["chop_14"] = (100.0 * np.log10((sum_tr14 / rng14).clip(lower=1.0)) / np.log10(14.0)).fillna(50.0)

    # False-move & trap-detection features (strictly causal)
    out["range_to_atr"] = ((high - low) / atr14.replace(0.0, np.nan)).fillna(1.0).clip(0.0, 10.0)

    bar_dir = np.where(close > open_, 1, np.where(close < open_, -1, 0))
    consec = np.zeros(len(out), dtype=float)
    run = 0
    for idx_b, d_val in enumerate(bar_dir):
        if d_val == 0:
            run = 0
        elif (d_val > 0 and run > 0) or (d_val < 0 and run < 0):
            run = max(-10, min(10, run + d_val))
        else:
            run = d_val
        consec[idx_b] = float(run)
    out["consec_dir_bars"] = consec

    out["vol_ratio_20"] = (vol / vol.rolling(20, min_periods=1).mean().replace(0.0, 1.0)).clip(0.0, 10.0)

    sma20 = close.rolling(20, min_periods=1).mean()
    std20 = close.rolling(20, min_periods=1).std().fillna(0.0)
    bb_up = sma20 + 2.0 * std20
    bb_lo = sma20 - 2.0 * std20
    bb_span = (bb_up - bb_lo).replace(0.0, np.nan)
    out["bb_width_20"] = ((bb_up - bb_lo) / sma20.replace(0.0, np.nan)).fillna(0.0) * 100.0
    out["bb_pos_20"] = ((close - bb_lo) / bb_span).fillna(0.5).clip(-0.5, 1.5)

    out["dist_swing_high_60_pct"] = ((close - high.rolling(60, min_periods=1).max()) / safe_close) * 100.0
    out["dist_swing_low_60_pct"] = ((close - low.rolling(60, min_periods=1).min()) / safe_close) * 100.0

    ema_5m = close.ewm(span=45, adjust=False).mean()
    ema_15m = close.ewm(span=135, adjust=False).mean()
    out["ema_align_score"] = (
        np.where(ema9 > ema20, 1.0, -1.0)
        + np.where(ema20 > ema50, 1.0, -1.0)
        + np.where(close > ema_5m, 1.0, -1.0)
        + np.where(close > ema_15m, 1.0, -1.0)
        + np.where(close > vwap, 1.0, -1.0)
    )

    # Causal 15-min Opening Range Breakout (09:15..09:29)
    hhmm = out["timestamp"].dt.hour * 100 + out["timestamp"].dt.minute
    in_orb = hhmm < 930
    orb_hi = high.where(in_orb).groupby(trade_date).ffill()
    orb_lo = low.where(in_orb).groupby(trade_date).ffill()
    orb_hi_day = high.where(in_orb).groupby(trade_date).cummax().groupby(trade_date).ffill()
    orb_lo_day = low.where(in_orb).groupby(trade_date).cummin().groupby(trade_date).ffill()
    out["orb_15m_pos"] = np.where(
        in_orb,
        0.0,
        np.where(close > orb_hi_day, 1.0, np.where(close < orb_lo_day, -1.0, 0.0)),
    )

    # Causal 5-min equivalent Supertrend direction (ATR50, mult=2.5)
    atr50 = tr.ewm(alpha=1.0 / 50.0, adjust=False).mean().to_numpy(dtype=float)
    hl2 = ((high + low) * 0.5).to_numpy(dtype=float)
    c_arr = close.to_numpy(dtype=float)
    st_dir = np.ones(len(out), dtype=float)
    upper_b = hl2 + 2.5 * atr50
    lower_b = hl2 - 2.5 * atr50
    f_ub = upper_b.copy()
    f_lb = lower_b.copy()
    for k in range(1, len(out)):
        f_ub[k] = upper_b[k] if (upper_b[k] < f_ub[k - 1] or c_arr[k - 1] > f_ub[k - 1]) else f_ub[k - 1]
        f_lb[k] = lower_b[k] if (lower_b[k] > f_lb[k - 1] or c_arr[k - 1] < f_lb[k - 1]) else f_lb[k - 1]
        if st_dir[k - 1] == 1.0:
            st_dir[k] = -1.0 if c_arr[k] < f_lb[k] else 1.0
        else:
            st_dir[k] = 1.0 if c_arr[k] > f_ub[k] else -1.0
    out["supertrend_5m_dir"] = st_dir

    out[FEATURE_COLUMNS] = out[FEATURE_COLUMNS].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    return out


def create_labels_with_meta(
    df: pd.DataFrame,
    horizon: int = 30,
    min_move: float = 35.0,
    sl_move: float = 20.0,
) -> Tuple[pd.Series, pd.Series, dict]:
    """
    Triple-Barrier forward labeling within `horizon` 1-min bars on the same trading day:
      1 = CALL: spot hits +min_move BEFORE hitting -sl_move
      2 = PUT : spot hits -min_move BEFORE hitting +sl_move
      0 = FLAT: chop / neither target hit cleanly before SL
    Returns (labels, label_end_ts, ambiguity_stats).
    """
    close = df["close"].to_numpy(dtype=float)
    high = df["high"].to_numpy(dtype=float)
    low = df["low"].to_numpy(dtype=float)
    ts_arr = df["timestamp"].to_numpy()
    dates = df["timestamp"].dt.date.to_numpy()
    n = len(df)
    labels = np.zeros(n, dtype=int)
    end_ts = ts_arr.copy()

    call_same_bar_ambig = 0
    put_same_bar_ambig = 0
    both_same_bar_ambig = 0

    for i in range(n - 1):
        end_idx = min(n, i + 1 + horizon)
        if dates[i + 1] != dates[i]:
            labels[i] = -1  # drop end-of-day bar
            continue

        c0 = close[i]
        call_tgt = c0 + min_move
        call_sl = c0 - sl_move
        put_tgt = c0 - min_move
        put_sl = c0 + sl_move

        call_ok = False
        put_ok = False
        call_done = False
        put_done = False
        call_end_j = i + 1
        put_end_j = i + 1
        last_j = i + 1
        c_amb = False
        p_amb = False

        for j in range(i + 1, end_idx):
            if dates[j] != dates[i]:
                break
            last_j = j
            hi = high[j]
            lo = low[j]
            if not call_done:
                if lo <= call_sl:
                    if hi >= call_tgt:
                        c_amb = True
                    call_done = True
                    call_end_j = j
                elif hi >= call_tgt:
                    call_ok = True
                    call_done = True
                    call_end_j = j
            if not put_done:
                if hi >= put_sl:
                    if lo <= put_tgt:
                        p_amb = True
                    put_done = True
                    put_end_j = j
                elif lo <= put_tgt:
                    put_ok = True
                    put_done = True
                    put_end_j = j
            if call_done and put_done:
                break

        if c_amb:
            call_same_bar_ambig += 1
        if p_amb:
            put_same_bar_ambig += 1
        if c_amb and p_amb:
            both_same_bar_ambig += 1

        if call_ok and not put_ok:
            labels[i] = 1
            end_ts[i] = ts_arr[call_end_j]
        elif put_ok and not call_ok:
            labels[i] = 2
            end_ts[i] = ts_arr[put_end_j]
        else:
            labels[i] = 0
            end_ts[i] = ts_arr[last_j]

    labels[-1] = -1
    valid_cnt = max(1, int(np.sum(labels >= 0)))
    ambig_stats = {
        "valid_bars": valid_cnt,
        "call_same_bar_ambig": call_same_bar_ambig,
        "put_same_bar_ambig": put_same_bar_ambig,
        "both_same_bar_ambig": both_same_bar_ambig,
        "any_ambig_pct": round((call_same_bar_ambig + put_same_bar_ambig - both_same_bar_ambig) / valid_cnt * 100.0, 3),
    }
    return (
        pd.Series(labels, index=df.index, name="label"),
        pd.Series(end_ts, index=df.index, name="label_end_ts"),
        ambig_stats,
    )


def create_labels(
    df: pd.DataFrame,
    horizon: int = 30,
    min_move: float = 35.0,
    sl_move: float = 20.0,
) -> pd.Series:
    labels, _, _ = create_labels_with_meta(df, horizon=horizon, min_move=min_move, sl_move=sl_move)
    return labels