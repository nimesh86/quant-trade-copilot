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

from datetime import datetime
from typing import Dict, List, Optional, Tuple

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

ACTIVE_CB_BARRIERS: Dict[str, float] = {
    "horizon": 60,
    "t_mult": 3.5,
    "s_mult": 2.0,
    "t_clip_min": 30.0,
    "t_clip_max": 90.0,
    "s_clip_min": 18.0,
    "s_clip_max": 55.0,
}

PUREDIR_V3_BARRIERS: Dict[str, float] = {
    "horizon": 120,
    "t_mult": 5.0,
    "s_mult": 2.5,
    "t_clip_min": 45.0,
    "t_clip_max": 140.0,
    "s_clip_min": 22.0,
    "s_clip_max": 75.0,
}

MODEL_PROFILES: Dict[str, Dict] = {
    "cfg2": {
        "display_name": "Opt+VIX Scale-Free CFG2",
        "barriers": CFG2_BARRIERS,
        "default_threshold": 0.42,
        "default_margin": 0.05,
        "model_type": "xgboost",
        "skip_expiry": False,
        "enforce_horizon": False,
        "warmup_days": 15,
    },
    "active_cb": {
        "display_name": "Opt+VIX Active CatBoost",
        "barriers": ACTIVE_CB_BARRIERS,
        "default_threshold": 0.42,
        "default_margin": 0.04,
        "model_type": "catboost",
        "skip_expiry": False,
        "enforce_horizon": False,
        "warmup_days": 15,
    },
    "puredir_v3": {
        "display_name": "Opt+VIX PureDir V3 (5-Seed)",
        "barriers": PUREDIR_V3_BARRIERS,
        "default_threshold": 0.63,
        "default_margin": 0.0,
        "model_type": "puredir_v3_ensemble",
        "skip_expiry": True,
        "enforce_horizon": True,
        "warmup_days": 45,
    },
    "lt65_35": {
        "display_name": "Opt+VIX LT65/35 (Linear+Tree)",
        "barriers": PUREDIR_V3_BARRIERS,
        "default_threshold": 0.65,
        "default_margin": 0.0,
        "default_sizing_mode": "cap_95pct",
        "default_max_lots": 100,
        "overflow_itm1_max_lots": 100,
        "model_type": "lt65_35_ensemble",
        "skip_expiry": True,
        "enforce_horizon": True,
        "warmup_days": 45,
    },
    "lt65_35_mc25": {
        "display_name": "Opt+VIX LT65/35 + M_C_2.5 (Blank)",
        "barriers": PUREDIR_V3_BARRIERS,
        "default_threshold": 0.65,
        "default_margin": 0.0,
        "default_sizing_mode": "cap_95pct",
        "secondary_sizing_mode": "cap_40pct",
        "secondary_threshold": 2.5,
        "default_max_lots": 100,
        "overflow_itm1_max_lots": 100,
        "model_type": "lt65_35_mc25_sleeve",
        "skip_expiry": True,
        "enforce_horizon": True,
        "warmup_days": 45,
    },
}


def resolve_optvix_profile(strategy_str: Optional[str]) -> str:
    """Single-source-of-truth profile resolver for Backtest, Paper, and Live."""
    s = str(strategy_str or "").strip().lower()
    if "mc25" in s or "mc_25" in s:
        return "lt65_35_mc25"
    if "puredir" in s or "pure_dir" in s or "v3" in s:
        return "puredir_v3"
    if "active" in s or "catboost" in s or "cb" in s:
        return "active_cb"
    if "cfg2" in s:
        return "cfg2"
    return "lt65_35"


def get_profile_sizing_defaults(strategy_name: Optional[str]) -> Tuple[str, int]:
    """Single-source-of-truth (sizing_mode, max_lots) defaults shared by Backtest, Paper, and Live."""
    prof = MODEL_PROFILES.get(resolve_optvix_profile(strategy_name), MODEL_PROFILES["lt65_35"])
    return (
        str(prof.get("default_sizing_mode", DEFAULT_SIZING_MODE)),
        int(prof.get("default_max_lots", DEFAULT_MAX_LOTS)),
    )


def get_overflow_itm1_max_lots(strategy_name: Optional[str]) -> int:
    """Returns max overflow ITM-1 lots allowed after ATM hits max_lots (0 = disabled)."""
    prof = MODEL_PROFILES.get(resolve_optvix_profile(strategy_name), MODEL_PROFILES["lt65_35"])
    return max(0, int(prof.get("overflow_itm1_max_lots", 0) or 0))


def parse_cap_pct_sizing_mode(sizing_mode: Optional[str]) -> Optional[float]:
    """Parses cap_XXpct (e.g. cap_50pct, cap_85pct, cap_95pct, cap_100pct) into a cash fraction in [0.05, 1.0]."""
    import re
    s = str(sizing_mode or "").strip().lower()
    m = re.fullmatch(r"cap_(\d{1,3})pct", s)
    if not m:
        return None
    pct = int(m.group(1))
    if pct <= 0 or pct > 100:
        return None
    return max(0.05, min(1.0, pct / 100.0))

# Explicitly disabled per user requirement
TRAILING_SL_ENABLED: bool = False
DEFAULT_THRESHOLD: float = 0.42
DEFAULT_MARGIN: float = 0.05
DEFAULT_COOLDOWN_BARS: int = 5
DEFAULT_SIZING_MODE: str = "cap_50pct"
DEFAULT_MAX_LOTS: int = 50
MIN_OPTION_PREMIUM: float = 2.0
NIFTY_LOT_SIZE: int = 65
NSE_FREEZE_LOTS: int = 27  # 27 * 65 = 1,755 qty per slice


def is_optvix_strategy_name(strategy_name: Optional[str]) -> bool:
    """Return True when strategy name refers to an Opt+VIX SF strategy/profile."""
    s = str(strategy_name or "").strip().lower()
    return ("optvix" in s) or ("opt_vix" in s) or ("opt+vix" in s)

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

PUREDIR_V3_FEATURES: List[str] = [
    # Oscillators & directional trend (no clock duplicates, no day_of_week!)
    "rsi", "rsi_5m", "rsi_15m", "rsi_slope_5", "rsi_5m_slope_5",
    "stoch_rsi_k", "williams_r", "cci", "mfi",
    "adx", "di_diff", "di_plus", "di_minus",
    "macd_hist_pct", "weekly_trend_slope", "bollinger_pct", "bollinger_width",
    # ATR-normalized momentum & intraday structure
    "close_ema20_atr", "close_ema50_atr", "close_ema150_atr",
    "ema9_20_atr", "ema20_50_atr",
    "ret_5m_atr", "ret_15m_atr", "ret_30m_atr", "ret_60m_atr",
    "dist_cdo_atr", "intraday_pos", "dist_day_high_atr", "dist_day_low_atr", "day_range_atr",
    "dist_pdh_atr", "dist_pdl_atr", "dist_pdc_atr", "opening_gap_atr",
    "vwap_dist_atr",
    # Volatility regime (drift-free rolling z-scores)
    "atr_ratio_1m_5m", "vol_regime", "atr_pct_z20d", "vix_z20d", "vix_rel_60m",
    "vix_chg_5m", "vix_chg_15m", "vix_spot_div_15m",
    # Option chain (z-scored & ATR-normalized, no duplicate oi_imbalance!)
    "pcr_oi_z5d", "pcr_oi_z20d", "pcr_vol_z5d", "vol_imbalance",
    "pcr_oi_chg_5m", "pcr_oi_chg_15m", "pcr_vol_chg_5m", "pcr_spot_div_15m",
    "ce_oi_chg_15m_pct", "pe_oi_chg_15m_pct",
    "call_wall_dist_atr", "put_wall_dist_atr", "wall_skew_atr",
    "straddle_pct_z5d", "straddle_pct_z20d", "straddle_chg_5m", "straddle_chg_15m", "straddle_crush_15m",
    "atm_ce_vol_to_oi", "atm_pe_vol_to_oi",
    "days_to_expiry", "is_expiry",
    # Micro candle shape & volume
    "candle_body_pct", "upper_shadow_pct", "lower_shadow_pct", "volume_ratio",
    # Multi-day ADR swing & session efficiency features
    "ret_1d_adr", "ret_3d_adr", "ret_5d_adr", "ret_10d_adr",
    "range_consumed_adr", "dist_cdo_adr",
    "eff_ratio_30", "eff_ratio_60",
    "ema60_240_atr", "ema60_slope_15", "pos_5d_range",
]


class PureDirV3Ensemble:
    """Plug-and-play 5-seed CatBoost + XGBoost binary directional ensemble.

    Exposes predict_proba(X) returning shape (N, 3): [0.0, p_call, 1 - p_call]
    so it slots seamlessly into make_3class_signals(..., threshold=0.63, margin=0.0).
    """

    def __init__(self, bundle_dir):
        import json
        from pathlib import Path
        import joblib
        from catboost import CatBoostClassifier

        bdir = Path(bundle_dir)
        self.manifest = json.loads((bdir / "manifest.json").read_text())
        self.cb_weight = float(self.manifest.get("cb_weight", 0.55))
        self.xgb_weight = float(self.manifest.get("xgb_weight", 0.45))
        self.features = list(self.manifest.get("features", PUREDIR_V3_FEATURES))
        self.cb_models = []
        for fn in self.manifest["cb_models"]:
            m = CatBoostClassifier()
            m.load_model(str(bdir / fn))
            self.cb_models.append(m)
        self.xgb_models = [joblib.load(bdir / fn) for fn in self.manifest["xgb_models"]]

    def predict_proba(self, X: pd.DataFrame) -> np.ndarray:
        Xf = X[self.features]
        p_cb = np.mean([m.predict_proba(Xf)[:, 1] for m in self.cb_models], axis=0)
        p_xgb = np.mean([m.predict_proba(Xf)[:, 1] for m in self.xgb_models], axis=0)
        p_call = np.clip(self.cb_weight * p_cb + self.xgb_weight * p_xgb, 0.0, 1.0)
        p_put = 1.0 - p_call
        out = np.zeros((len(Xf), 3), dtype=float)
        out[:, 1] = p_call
        out[:, 2] = p_put
        return out


class PureDirLT6535Ensemble:
    """Blends 65% PureDirV3Ensemble (5-seed CB+XGB) + 35% LogisticRegression(C=0.05) on identical 81 features.

    Exposes predict_proba(X) returning shape (N, 3): [0.0, p_call, 1 - p_call]
    for seamless SSOT parity across Backtest, Paper, and Live.
    """

    def __init__(self, bundle_dir):
        import json
        from pathlib import Path
        import joblib

        bdir = Path(bundle_dir)
        self.tree = PureDirV3Ensemble(bdir)
        mpath = bdir / "manifest_lt65_35.json"
        self.manifest = json.loads(mpath.read_text()) if mpath.exists() else {}
        self.tree_weight = float(self.manifest.get("tree_weight", 0.65))
        self.lr_weight = float(self.manifest.get("lr_weight", 0.35))
        self.features = list(self.manifest.get("features", PUREDIR_V3_FEATURES))
        lr_name = str(self.manifest.get("lr_model", "lr_v3_81.joblib"))
        self.lr_model = joblib.load(bdir / lr_name)

    def predict_proba(self, X: pd.DataFrame) -> np.ndarray:
        Xf = X[self.features].apply(pd.to_numeric, errors="coerce").replace([np.inf, -np.inf], np.nan).fillna(0.0)
        p_tree = self.tree.predict_proba(Xf)[:, 1]
        p_lr = self.lr_model.predict_proba(Xf.to_numpy(dtype=float))[:, 1]
        p_call = np.clip(self.tree_weight * p_tree + self.lr_weight * p_lr, 0.0, 1.0)
        out = np.zeros((len(Xf), 3), dtype=float)
        out[:, 1] = p_call
        out[:, 2] = 1.0 - p_call
        return out


MC25_TEMPORAL_SOURCE_COLS: Tuple[str, ...] = (
    "ret_15m_atr", "eff_ratio_30", "eff_ratio_60", "pcr_oi_z20d",
    "straddle_pct_z20d", "vix_z20d", "di_diff", "close_ema20_atr", "vwap_dist_atr",
)


def compute_mc25_temporal_features(df: pd.DataFrame) -> pd.DataFrame:
    """Adds the 20 causal velocity/delta features used by frozen M_C_2.5 on top of PureDir V3 (81 -> 101)."""
    d = df.copy()
    tdate = d["tdate"]
    new_cols: Dict[str, np.ndarray] = {}
    for col in MC25_TEMPORAL_SOURCE_COLS:
        if col in d.columns:
            g = d.groupby(tdate)[col]
            new_cols[f"{col}_d15"] = g.diff(15).fillna(0.0).to_numpy(dtype=np.float32)
            new_cols[f"{col}_d30"] = g.diff(30).fillna(0.0).to_numpy(dtype=np.float32)
    ts = pd.to_datetime(d["datetime_ist"])
    mins_since_open = ((ts.dt.hour * 60 + ts.dt.minute) - 555).clip(0, 375).to_numpy(dtype=np.float32) / 375.0
    new_cols["tod_frac"] = mins_since_open
    new_cols["day_rng_vs_atr"] = (d["day_range_atr"] / (d["atr_pct_z20d"].abs() + 1.0)).clip(0, 20).fillna(0.0).to_numpy(dtype=np.float32)
    return pd.concat([d, pd.DataFrame(new_cols, index=d.index)], axis=1)


class MC25RegModel:
    """Frozen blank-day MFE-asymmetry regressor (50% Ridge(alpha=500) + 50% HistGBR)."""

    def __init__(self, bundle_dir):
        import json
        from pathlib import Path
        import joblib

        bdir = Path(bundle_dir)
        mpath = bdir / "manifest_mc25.json"
        self.manifest = json.loads(mpath.read_text()) if mpath.exists() else {}
        art_name = str(self.manifest.get("artifact", "mc_reg_v1_101.joblib"))
        bundle = joblib.load(bdir / art_name)
        self.ridge = bundle["ridge"]
        self.hgbr = bundle["hgbr"]
        self.ridge_weight = float(bundle.get("ridge_weight", 0.5))
        self.hgbr_weight = float(bundle.get("hgbr_weight", 0.5))
        self.features = list(bundle["features"])
        self.default_threshold = float(self.manifest.get("default_threshold", 2.5))

    def predict_score(self, feat_df: pd.DataFrame) -> np.ndarray:
        Xf = feat_df[self.features].apply(pd.to_numeric, errors="coerce").replace([np.inf, -np.inf], np.nan).to_numpy(dtype=np.float32)
        return self.ridge_weight * self.ridge.predict(Xf) + self.hgbr_weight * self.hgbr.predict(Xf)


def compute_puredir_v3_features(df: pd.DataFrame) -> pd.DataFrame:
    """Compute all 81 strictly causal drift-free PureDir V3 features (SSOT)."""
    d = compute_optvix_sf_features(df)
    eps = 1e-6
    close = d["close"].astype(float)
    high = d["high"].astype(float)
    low = d["low"].astype(float)
    open_p = d["open"].astype(float)
    atr5 = d["atr_5m"].astype(float).clip(lower=1.0)
    tdate = d["tdate"]

    # Causal rolling z-scores (5d ~ 1875 1m bars, 20d ~ 7500 1m bars)
    for col, win, name in (
        ("pcr_oi", 1875, "pcr_oi_z5d"),
        ("pcr_oi", 7500, "pcr_oi_z20d"),
        ("pcr_vol", 1875, "pcr_vol_z5d"),
        ("straddle_pct", 1875, "straddle_pct_z5d"),
        ("straddle_pct", 7500, "straddle_pct_z20d"),
        ("vix_close", 7500, "vix_z20d"),
        ("atr_pct", 7500, "atr_pct_z20d"),
    ):
        rm = d[col].rolling(win, min_periods=200).mean()
        rs = d[col].rolling(win, min_periods=200).std().replace(0, np.nan)
        d[name] = ((d[col] - rm) / (rs + eps)).clip(-4.0, 4.0).fillna(0.0)

    # ATR-normalized trend & momentum
    ema9 = close.ewm(span=9, adjust=False).mean()
    ema20 = close.ewm(span=20, adjust=False).mean()
    ema50 = close.ewm(span=50, adjust=False).mean()
    ema150 = close.ewm(span=150, adjust=False).mean()

    d["close_ema20_atr"] = ((close - ema20) / atr5).clip(-10, 10)
    d["close_ema50_atr"] = ((close - ema50) / atr5).clip(-15, 15)
    d["close_ema150_atr"] = ((close - ema150) / atr5).clip(-20, 20)
    d["ema9_20_atr"] = ((ema9 - ema20) / atr5).clip(-8, 8)
    d["ema20_50_atr"] = ((ema20 - ema50) / atr5).clip(-10, 10)

    for k in (5, 15, 30, 60):
        d[f"ret_{k}m_atr"] = ((close - close.shift(k)) / atr5).clip(-15, 15).fillna(0.0)

    # Intraday structure (causal)
    day_open = open_p.groupby(tdate).transform("first")
    day_high = high.groupby(tdate).cummax()
    day_low = low.groupby(tdate).cummin()
    day_rng = (day_high - day_low).replace(0, np.nan)

    d["dist_cdo_atr"] = ((close - day_open) / atr5).clip(-20, 20).fillna(0.0)
    d["intraday_pos"] = ((close - day_low) / (day_rng + eps)).clip(0, 1).fillna(0.5)
    d["dist_day_high_atr"] = ((close - day_high) / atr5).clip(-20, 0).fillna(0.0)
    d["dist_day_low_atr"] = ((close - day_low) / atr5).clip(0, 20).fillna(0.0)
    d["day_range_atr"] = ((day_high - day_low) / atr5).clip(0, 30).fillna(0.0)

    # Previous day levels (causal daily shift(1))
    daily = d.groupby(tdate).agg(pd_h=("high", "max"), pd_l=("low", "min"), pd_c=("close", "last")).shift(1)
    pd_h = tdate.map(daily["pd_h"])
    pd_l = tdate.map(daily["pd_l"])
    pd_c = tdate.map(daily["pd_c"])
    d["dist_pdh_atr"] = ((close - pd_h) / atr5).clip(-25, 25).fillna(0.0)
    d["dist_pdl_atr"] = ((close - pd_l) / atr5).clip(-25, 25).fillna(0.0)
    d["dist_pdc_atr"] = ((close - pd_c) / atr5).clip(-25, 25).fillna(0.0)
    d["opening_gap_atr"] = ((day_open - pd_c) / atr5).clip(-20, 20).fillna(0.0)

    # VWAP distance in ATR units
    hlc3 = (high + low + close) / 3.0
    vol = d["volume"].astype(float).replace(0, 100.0)
    vwap = (hlc3 * vol).groupby(tdate).cumsum() / vol.groupby(tdate).cumsum().replace(0, 1.0)
    d["vwap_dist_atr"] = ((close - vwap) / atr5).clip(-15, 15).fillna(0.0)

    # Option wall structure (ATR-normalized & drift-free)
    d["call_wall_dist_atr"] = ((d["call_wall_strike"] - close) / atr5).clip(-30, 30).fillna(0.0)
    d["put_wall_dist_atr"] = ((close - d["put_wall_strike"]) / atr5).clip(-30, 30).fillna(0.0)
    d["wall_skew_atr"] = d["call_wall_dist_atr"] - d["put_wall_dist_atr"]
    d["is_expiry"] = (d["days_to_expiry"] == 0).astype(int)

    # Option-flow vs spot-price divergence (causal)
    spot_ret15 = d.groupby(tdate)["close"].pct_change(15) * 100.0
    d["pcr_spot_div_15m"] = (d["pcr_oi_chg_15m"] - spot_ret15 * 0.1).clip(-2, 2).fillna(0.0)
    d["straddle_crush_15m"] = (d["straddle_chg_15m"] / (spot_ret15.abs() + 0.05)).clip(-5, 5).fillna(0.0)
    d["vix_spot_div_15m"] = (d["vix_chg_15m"] + spot_ret15 * 0.05).clip(-1, 1).fillna(0.0)

    # Directional ADX & RSI slopes
    d["di_diff"] = d["di_plus"] - d["di_minus"]
    d["rsi_slope_5"] = d.groupby(tdate)["rsi"].diff(5).fillna(0.0)
    d["rsi_5m_slope_5"] = d.groupby(tdate)["rsi_5m"].diff(5).fillna(0.0)

    # Multi-day ADR swing & session efficiency features
    daily_c = d.groupby(tdate)["close"].last()
    daily_tr = (d.groupby(tdate)["high"].max() - d.groupby(tdate)["low"].min()).rolling(10, min_periods=2).mean()
    adr10 = tdate.map(daily_tr.shift(1)).fillna(150.0).clip(lower=30.0)
    for nd in (1, 3, 5, 10):
        prev_c = tdate.map(daily_c.shift(nd))
        d[f"ret_{nd}d_adr"] = ((close - prev_c) / adr10).clip(-8, 8).fillna(0.0)
    d["range_consumed_adr"] = ((day_high - day_low) / adr10).clip(0, 4).fillna(0.0)
    d["dist_cdo_adr"] = ((close - day_open) / adr10).clip(-3, 3).fillna(0.0)

    abs_chg = close.diff().abs()
    for w in (30, 60):
        net_chg = (close - close.shift(w)).abs()
        tot_chg = abs_chg.rolling(w, min_periods=5).sum().replace(0, np.nan)
        d[f"eff_ratio_{w}"] = (net_chg / tot_chg).clip(0, 1).fillna(0.0)

    ema60 = close.ewm(span=60, adjust=False).mean()
    ema240 = close.ewm(span=240, adjust=False).mean()
    d["ema60_240_atr"] = ((ema60 - ema240) / atr5).clip(-20, 20)
    d["ema60_slope_15"] = ((ema60 - ema60.shift(15)) / atr5).clip(-10, 10).fillna(0.0)

    rh5 = high.rolling(1875, min_periods=100).max()
    rl5 = low.rolling(1875, min_periods=100).min()
    d["pos_5d_range"] = ((close - rl5) / (rh5 - rl5 + eps)).clip(0, 1).fillna(0.5)

    d[PUREDIR_V3_FEATURES] = d[PUREDIR_V3_FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    return d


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


def compute_atr_barriers(atr_5m: np.ndarray, profile: str = "cfg2") -> Tuple[np.ndarray, np.ndarray]:
    """Return validated fixed spot (target_pts, sl_pts) arrays — NO trailing SL."""
    b = MODEL_PROFILES.get(profile, MODEL_PROFILES["cfg2"])["barriers"]
    t_pts = np.clip(b["t_mult"] * atr_5m, b["t_clip_min"], b["t_clip_max"])
    s_pts = np.clip(b["s_mult"] * atr_5m, b["s_clip_min"], b["s_clip_max"])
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
    max_hold_bars: int = 0,
) -> Tuple[int, str]:
    """Strictly causal fixed SL/Target evaluation (conservative SL-first, NO trailing SL).

    When max_hold_bars > 0, enforces matching training horizon exit ('HORIZON').
    """
    n = len(highs)
    end_idx = min(n, entry_idx + 1 + max_hold_bars) if max_hold_bars > 0 else n
    exit_idx = entry_idx + 1
    reason = "EOD"
    for j in range(entry_idx + 1, end_idx):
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
    if max_hold_bars > 0 and exit_idx == entry_idx + max_hold_bars:
        return exit_idx, "HORIZON"
    return exit_idx, reason


def evaluate_optvix_sf_live_signal(
    merged_df: pd.DataFrame,
    model,
    profile: str = "lt65_35",
    threshold: Optional[float] = None,
    margin: Optional[float] = None,
    depth_snapshot: Optional[Dict] = None,
) -> Dict:
    """Single-source-of-truth live/paper signal evaluator matching BacktestEngine identically.

    Optional `depth_snapshot` (live top-5 bid/ask order book) is logged for verification/audit
    without diverging from the backtest signal contract.
    """
    prof = MODEL_PROFILES.get(profile, MODEL_PROFILES["cfg2"])
    thr = float(threshold if threshold is not None else prof["default_threshold"])
    mrg = float(margin if margin is not None else prof["default_margin"])
    horizon_m = int(prof["barriers"]["horizon"])
    skip_expiry = bool(prof.get("skip_expiry", False))
    enforce_horizon = bool(prof.get("enforce_horizon", False))

    if merged_df.empty or model is None or len(merged_df) < 30:
        return {"action": "HOLD", "sig": 0, "profile": profile, "trailing_sl_enabled": TRAILING_SL_ENABLED}

    if profile in ("puredir_v3", "lt65_35", "lt65_35_mc25"):
        feat_df = compute_puredir_v3_features(merged_df)
        feat_cols = PUREDIR_V3_FEATURES
    else:
        feat_df = compute_optvix_sf_features(merged_df)
        feat_cols = ALL_OPTVIX_SF_FEATURES

    last_row = feat_df.iloc[-1:]
    if "pcr_oi" not in last_row or pd.isna(last_row["pcr_oi"].iloc[0]):
        return {"action": "HOLD", "sig": 0, "profile": profile, "trailing_sl_enabled": TRAILING_SL_ENABLED}

    if skip_expiry and int(last_row["days_to_expiry"].iloc[0]) == 0:
        return {
            "action": "HOLD",
            "direction": None,
            "sig": 0,
            "profile": profile,
            "strategy_name": prof["display_name"],
            "reason": "SKIP_EXPIRY",
            "trailing_sl_enabled": TRAILING_SL_ENABLED,
            "enforce_horizon": enforce_horizon,
            "max_hold_minutes": horizon_m,
        }

    probs = model.predict_proba(last_row[feat_cols])
    sig = int(make_3class_signals(probs, threshold=thr, margin=mrg)[0])
    spot_px = float(last_row["close"].iloc[0])
    atr5 = float(last_row["atr_5m"].iloc[0])
    t_arr, s_arr = compute_atr_barriers(np.array([atr5], dtype=float), profile=profile)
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
        "profile": profile,
        "strategy_name": prof["display_name"],
        "bar_ts": str(last_row["datetime_ist"].iloc[0]) if "datetime_ist" in last_row else "",
        "is_stale": bool(
            "datetime_ist" in last_row
            and "09:20" <= pd.Timestamp.now(tz="Asia/Kolkata").strftime("%H:%M") <= "15:15"
            and (pd.Timestamp.now(tz="Asia/Kolkata").tz_localize(None) - pd.to_datetime(last_row["datetime_ist"].iloc[0]).tz_localize(None)) > pd.Timedelta(minutes=5)
        ),
        "p_call": round(float(probs[0, 1]), 4),
        "p_put": round(float(probs[0, 2]), 4),
        "spot_price": round(spot_px, 2),
        "target_pts": round(t_pts, 2),
        "sl_pts": round(s_pts, 2),
        "spot_target": round(spot_tgt, 2) if spot_tgt is not None else None,
        "spot_sl": round(spot_sl, 2) if spot_sl is not None else None,
        "trailing_sl_enabled": TRAILING_SL_ENABLED,
        "enforce_horizon": enforce_horizon,
        "max_hold_minutes": horizon_m,
        "cooldown_minutes": DEFAULT_COOLDOWN_BARS,
        "threshold": thr,
        "margin": mrg,
        "depth_snapshot": depth_snapshot,
    }


def evaluate_optvix_sf_live_exit(pos: Dict, spot_ltp: float, now: datetime) -> Optional[str]:
    """Single-source-of-truth tick exit check for Opt+VIX SF positions.

    Enforces fixed spot_sl / spot_target, optional horizon max-hold (PureDir V3),
    and 15:15 IST EOD square-off. Trailing SL is strictly DISABLED.
    """
    hm = now.strftime("%H:%M")
    if hm >= "15:15":
        return "TIME_EXIT"

    spot_sl = pos.get("spot_sl")
    spot_tgt = pos.get("spot_target")
    trend = str(pos.get("trend") or pos.get("direction") or "").upper()
    is_call = trend in ("BULLISH", "CALL", "BUY_CE", "CE")

    if is_call:
        if spot_sl is not None and spot_ltp <= float(spot_sl):
            return "SL"
        if spot_tgt is not None and spot_ltp >= float(spot_tgt):
            return "TARGET"
    else:
        if spot_sl is not None and spot_ltp >= float(spot_sl):
            return "SL"
        if spot_tgt is not None and spot_ltp <= float(spot_tgt):
            return "TARGET"

    if pos.get("enforce_horizon") and pos.get("max_hold_minutes") and pos.get("entry_time_iso"):
        try:
            entry_dt = datetime.fromisoformat(str(pos["entry_time_iso"]))
            if (now - entry_dt).total_seconds() >= float(pos["max_hold_minutes"]) * 60.0:
                return "HORIZON"
        except Exception:
            pass

    return None


def handle_optvix_sf_position_tick(daemon: Any, pos: Dict, symbol: str, ltp: float, now: datetime) -> None:
    """Single-source-of-truth tick handler for open Opt+VIX SF positions (Paper & Live)."""
    from datetime import timedelta

    contract_sym = pos.get("contract", "")
    pos_sym = pos.get("symbol", "")
    if symbol in ("NIFTY", "NIFTY 50", "NIFTY50") or symbol == pos_sym:
        pos["current_underlying"] = ltp
        ex_reason = evaluate_optvix_sf_live_exit(pos, ltp, now)
        if ex_reason:
            cur_opt = float(pos.get("current_price") or pos["entry_price"])
            daemon._close_active_trade(
                reason=ex_reason,
                exit_price=cur_opt,
                exit_time=now,
                opt_pts=round(cur_opt - pos["entry_price"], 2),
                trade_to_close=pos,
            )
            daemon._optvix_cooldown_until = now + timedelta(minutes=DEFAULT_COOLDOWN_BARS)
    elif (
        symbol == contract_sym
        or symbol.replace(" ", "").upper() == contract_sym.replace(" ", "").upper()
        or symbol == pos.get("trading_symbol")
    ):
        pos["has_live_option_tick"] = True
        pos["current_price"] = ltp
        pts_opt = round(ltp - pos["entry_price"], 2)
        pos["points_gained"] = pts_opt
        pos["points"] = pts_opt
        pos["unrealized_pnl"] = round(pts_opt * pos["units"], 2)


def run_optvix_sf_signal_evaluation(daemon: Any, now: datetime, mode_label: str, on_signal) -> None:
    """Single-source-of-truth Opt+VIX SF entry evaluator shared by Paper & Live daemons.

    `on_signal(sig_res, p_dir, depth_snap)` executes the thin mode-specific open/recommend action.
    """
    import logging as _logging
    _log = _logging.getLogger("optvix_sf_core")
    eq_strat = str(getattr(daemon, "equity_strategy", "") or "").lower()
    if "NIFTY" not in getattr(daemon, "enabled_indices", ["NIFTY", "SENSEX"]):
        return
    try:
        cd_until = getattr(daemon, "_optvix_cooldown_until", None)
        if cd_until is not None and now < cd_until:
            return
        from trading_engine.backtest_engine.optvix_sf_engine import _load_model, _load_spot_and_options_from_db
        hm_now = now.strftime("%H:%M")
        if "09:20" <= hm_now <= "15:00":
            profile = resolve_optvix_profile(eq_strat)
            warmup_days = int(MODEL_PROFILES[profile].get("warmup_days", 15))
            today_s = now.strftime("%Y-%m-%d")
            merged_df, _ = _load_spot_and_options_from_db(today_s, today_s, warmup_days=warmup_days)
            depth_snap = getattr(daemon, "latest_depth", None)
            sig_res = evaluate_optvix_sf_live_signal(
                merged_df, _load_model(profile=profile), profile=profile, depth_snapshot=depth_snap
            )
            daemon._last_optvix_eval = sig_res
            if sig_res.get("sig", 0) in (1, 2):
                p_dir = sig_res["p_call"] if sig_res["sig"] == 1 else sig_res["p_put"]
                _log.info(
                    f"🧪 [OPTVIX-SF {mode_label} SIGNAL | {profile}] {sig_res['direction']} | Spot: {sig_res['spot_price']:.2f} | "
                    f"P={p_dir:.3f} | T={sig_res['target_pts']} SL={sig_res['sl_pts']} | Trail=OFF"
                )
                on_signal(sig_res, p_dir, depth_snap)
    except Exception as e:
        _log.warning(f"Opt+VIX-SF {mode_label} evaluation error: {e}")


def plan_optvix_entry_legs(
    profile: str,
    direction: str,
    spot_price: float,
    equity: float,
    available_capital: float,
    atm_raw_price: float,
    atm_contract_symbol: str,
    atm_strike: Optional[float] = None,
    itm1_raw_price: Optional[float] = None,
    itm1_contract_symbol: Optional[str] = None,
    sl_pts: float = 0.0,
    sizing_mode: Optional[str] = None,
    max_lots: Optional[int] = None,
    overflow_itm1_max_lots: Optional[int] = None,
    slippage_per_side: float = 0.0,
    min_premium: float = MIN_OPTION_PREMIUM,
    lot_size: int = NIFTY_LOT_SIZE,
    freeze_lots: int = NSE_FREEZE_LOTS,
) -> Dict:
    """Single-source-of-truth Opt+VIX entry sizing & multi-leg planner (Backtest, Paper & Live).

    Guarantees identical rules across all three engines:
      1. Minimum option premium floor (`> min_premium`, default ₹2.00)
      2. Slippage applied BEFORE sizing (`cost_per_lot = eff_entry * lot_size`)
      3. Profile-driven `cap_XXpct` / `fixed_1` / risk-based lot sizing (`max_lots`)
      4. Dynamic ITM-1 overflow leg (`ATM - 50` CE / `ATM + 50` PE) when ATM hits `max_lots`
         and remaining cap budget + cash can buy >= 1 lot of ITM-1.
    """
    prof_cfg = MODEL_PROFILES.get(profile, MODEL_PROFILES["lt65_35"])
    eff_sizing_mode = str(sizing_mode or prof_cfg.get("default_sizing_mode", DEFAULT_SIZING_MODE)).strip().lower()
    eff_max_lots = int(max_lots if max_lots is not None else prof_cfg.get("default_max_lots", DEFAULT_MAX_LOTS))
    eff_overflow_max = int(
        overflow_itm1_max_lots
        if overflow_itm1_max_lots is not None
        else prof_cfg.get("overflow_itm1_max_lots", 0)
    )
    is_call = str(direction or "").upper() in ("CALL", "CE", "BUY_CE", "BULLISH", "LONG")
    opt_type = "CE" if is_call else "PE"
    resolved_atm = float(atm_strike if atm_strike is not None else round(float(spot_price) / 50.0) * 50.0)
    slip = max(0.0, float(slippage_per_side or 0.0))

    raw_atm = float(atm_raw_price or 0.0)
    if raw_atm <= float(min_premium):
        return {
            "allowed": False,
            "reason": f"ATM option premium ₹{raw_atm:.2f} <= min floor ₹{min_premium:.2f}",
            "legs": [],
            "total_required_margin": 0.0,
            "total_lots": 0,
            "total_qty": 0,
            "sizing_mode": eff_sizing_mode,
            "max_lots": eff_max_lots,
            "overflow_itm1_max_lots": eff_overflow_max,
        }

    eff_entry = round(raw_atm + slip, 2)
    cost_per_lot = eff_entry * int(lot_size)
    avail = max(0.0, float(available_capital))
    eq = max(0.0, float(equity))
    affordable_lots = int(avail // cost_per_lot) if cost_per_lot > 0 else 0
    if affordable_lots < 1:
        return {
            "allowed": False,
            "reason": f"Insufficient capital: 1 lot requires ₹{cost_per_lot:,.2f}, available ₹{avail:,.2f}",
            "legs": [],
            "total_required_margin": 0.0,
            "total_lots": 0,
            "total_qty": 0,
            "sizing_mode": eff_sizing_mode,
            "max_lots": eff_max_lots,
            "overflow_itm1_max_lots": eff_overflow_max,
        }

    est_opt_sl_pts = max(5.0, 0.50 * float(sl_pts or 0.0))
    risk_per_lot = est_opt_sl_pts * int(lot_size)
    cap_frac = parse_cap_pct_sizing_mode(eff_sizing_mode)

    if "7" in eff_sizing_mode and "risk" in eff_sizing_mode:
        target_lots = max(1, int((eq * 0.07) // risk_per_lot))
    elif "10" in eff_sizing_mode and "risk" in eff_sizing_mode:
        target_lots = max(1, int((eq * 0.10) // risk_per_lot))
    elif "fixed" in eff_sizing_mode:
        target_lots = 1
    elif "compounding_7pct" in eff_sizing_mode:
        target_lots = max(1, int((eq * 0.07) // risk_per_lot))
    else:
        _cf = cap_frac if cap_frac is not None else 0.50
        target_lots = max(1, int((eq * _cf) // cost_per_lot))

    lots = min(eff_max_lots, affordable_lots, target_lots)
    qty = lots * int(lot_size)
    n_slices = (lots + int(freeze_lots) - 1) // int(freeze_lots)
    atm_margin = round(cost_per_lot * lots, 2)

    legs = [
        {
            "leg": "ATM",
            "strike": resolved_atm,
            "option_type": opt_type,
            "contract_symbol": str(atm_contract_symbol or ""),
            "raw_entry": round(raw_atm, 2),
            "eff_entry": eff_entry,
            "lots": lots,
            "qty": qty,
            "n_slices": n_slices,
            "cost_per_lot": round(cost_per_lot, 2),
            "required_margin": atm_margin,
        }
    ]
    total_margin = atm_margin
    total_lots = lots
    total_qty = qty

    # Dynamic Overflow Leg: ONLY when ATM hits max_lots AND remaining cap budget can buy >= 1 lot ITM-1
    if (
        eff_overflow_max > 0
        and lots >= eff_max_lots
        and "fixed" not in eff_sizing_mode
        and itm1_raw_price is not None
        and float(itm1_raw_price) > float(min_premium)
    ):
        _ov_cf = cap_frac if cap_frac is not None else 0.50
        budget_rem = (eq * _ov_cf) - atm_margin
        cash_left = avail - atm_margin
        if budget_rem > 0 and cash_left > 0:
            raw_itm = float(itm1_raw_price)
            eff_itm_entry = round(raw_itm + slip, 2)
            cpl_itm = eff_itm_entry * int(lot_size)
            lots_itm = min(eff_overflow_max, int(cash_left // cpl_itm), int(budget_rem // cpl_itm))
            if lots_itm >= 1:
                itm_strike = resolved_atm - 50.0 if is_call else resolved_atm + 50.0
                qty_itm = lots_itm * int(lot_size)
                ns_itm = (lots_itm + int(freeze_lots) - 1) // int(freeze_lots)
                itm_margin = round(cpl_itm * lots_itm, 2)
                legs.append(
                    {
                        "leg": "ITM-1_OVERFLOW",
                        "strike": itm_strike,
                        "option_type": opt_type,
                        "contract_symbol": str(itm1_contract_symbol or ""),
                        "raw_entry": round(raw_itm, 2),
                        "eff_entry": eff_itm_entry,
                        "lots": lots_itm,
                        "qty": qty_itm,
                        "n_slices": ns_itm,
                        "cost_per_lot": round(cpl_itm, 2),
                        "required_margin": itm_margin,
                    }
                )
                total_margin = round(total_margin + itm_margin, 2)
                total_lots += lots_itm
                total_qty += qty_itm

    return {
        "allowed": True,
        "reason": "OK",
        "legs": legs,
        "total_required_margin": total_margin,
        "total_lots": total_lots,
        "total_qty": total_qty,
        "sizing_mode": eff_sizing_mode,
        "max_lots": eff_max_lots,
        "overflow_itm1_max_lots": eff_overflow_max,
    }


def is_live_index_enabled(live_daemon) -> bool:
    """Return True only when Live Trading is actively armed and Index live mode is enabled."""
    if live_daemon is None:
        return False
    mode = str(getattr(live_daemon, "index_live_mode", "Disabled") or "Disabled").strip().lower()
    armed = bool(getattr(live_daemon, "is_armed", False))
    return armed and mode in ("automatic", "manual")


def sync_paper_balance_to_live(
    paper_daemon,
    live_daemon,
    trigger: str = "manual",
    min_delta: float = 0.01,
    refresh_broker: bool = True,
) -> Dict:
    """Conditionally sync Paper equity capital to match Live broker balance.

    - When Live Index trading is DISABLED: returns immediately (no broker API call, no balance check).
    - When Live Index trading is ENABLED: pulls the latest Live balance via `sync_broker_data(force=True)`
      (when `refresh_broker=True`), computes exact difference vs Paper equity capital, and calls
      `paper_daemon.adjust_funds(segment="index", action="DEPOSIT"|"WITHDRAW", amount=abs(diff), ...)`.
    """
    import logging as _logging
    _log = _logging.getLogger("optvix_sf_core")

    if paper_daemon is None or not is_live_index_enabled(live_daemon):
        return {"synced": False, "reason": "LIVE_DISABLED", "trigger": trigger, "delta": 0.0}

    try:
        if refresh_broker and hasattr(live_daemon, "sync_broker_data"):
            live_daemon.sync_broker_data(force=True)
        live_avail = float(
            getattr(live_daemon, "available_fno", 0.0)
            or getattr(live_daemon, "equity_available_capital", 0.0)
            or 0.0
        )
        if live_avail <= 0.0:
            return {"synced": False, "reason": "INVALID_LIVE_BALANCE", "trigger": trigger, "delta": 0.0}

        paper_bal = float(getattr(paper_daemon, "equity_available_capital", 0.0) or 0.0)
        diff = round(live_avail - paper_bal, 2)
        if abs(diff) < float(min_delta):
            return {
                "synced": True,
                "adjusted": False,
                "reason": "ALREADY_ALIGNED",
                "trigger": trigger,
                "live_balance": round(live_avail, 2),
                "paper_balance": round(paper_bal, 2),
                "delta": 0.0,
            }

        action = "DEPOSIT" if diff > 0 else "WITHDRAW"
        res = paper_daemon.adjust_funds(
            segment="index",
            action=action,
            amount=abs(diff),
            note=f"Auto Live-Sync ({trigger}): live ₹{live_avail:,.2f} vs paper ₹{paper_bal:,.2f}",
        )
        _log.info(
            f"💰 [LIVE->PAPER SYNC | {trigger}] {action} ₹{abs(diff):,.2f} | "
            f"Paper ₹{paper_bal:,.2f} -> ₹{live_avail:,.2f}"
        )
        return {
            "synced": True,
            "adjusted": True,
            "action": action,
            "trigger": trigger,
            "live_balance": round(live_avail, 2),
            "paper_balance_before": round(paper_bal, 2),
            "delta": diff,
            "result": res,
        }
    except Exception as e:
        _log.warning(f"Live->Paper balance sync failed ({trigger}): {e}")
        return {"synced": False, "reason": str(e), "trigger": trigger, "delta": 0.0}


def build_optvix_sf_diagnostics(daemon: Any, now: Optional[datetime] = None) -> Dict:
    """Single-source-of-truth NIFTY UI diagnostics & 7-item checklist for Opt+VIX strategies.

    Replaces the legacy dual_xgboost_macro checklist (10:05 start, RSI/BB/MACD/43%)
    when an Opt+VIX profile is active across Paper & Live.
    """
    from trading_engine.core.trading_calendar import to_ist
    from trading_engine.core.trading_rules import is_time_in_blocked_intervals, parse_blocked_intervals

    now_dt = now or to_ist()
    eq_strat = str(getattr(daemon, "equity_strategy", "") or "optvix_lt65_35")
    profile = resolve_optvix_profile(eq_strat)
    prof = MODEL_PROFILES.get(profile, MODEL_PROFILES["lt65_35"])
    thr = float(prof.get("default_threshold", 0.65))
    thr_pct = f"{int(round(thr * 100))}%"
    b = prof["barriers"]
    sizing_mode, max_lots = get_profile_sizing_defaults(eq_strat)
    ovf_max = get_overflow_itm1_max_lots(eq_strat)
    skip_exp = bool(prof.get("skip_expiry", False))

    hm_now = now_dt.strftime("%H:%M")
    raw_slots = getattr(daemon, "equity_blocked_time_slots", None)
    blocked_intervals = parse_blocked_intervals(raw_slots or [])
    in_blocked = bool(blocked_intervals and is_time_in_blocked_intervals(hm_now, blocked_intervals))
    in_window = ("09:20" <= hm_now <= "15:00") and not in_blocked

    last_ev = getattr(daemon, "_last_optvix_eval", None) or {}
    has_eval = bool(last_ev.get("profile") == profile and ("p_call" in last_ev or last_ev.get("reason") == "SKIP_EXPIRY"))

    # Expiry gate
    is_exp_blocked = last_ev.get("reason") == "SKIP_EXPIRY"
    c2_ok = (not skip_exp) or (has_eval and not is_exp_blocked)
    c2_curr = "Expiry Day (SKIPPED)" if is_exp_blocked else ("Non-Expiry" if has_eval else ("Skip Expiry ON" if skip_exp else "Allowed"))

    # Cooldown gate (5m)
    cd_until = getattr(daemon, "_optvix_cooldown_until", None)
    last_nifty_ex = getattr(daemon, "last_nifty_exit_time", None)
    cd_active = False
    if cd_until is not None and now_dt < cd_until:
        cd_active = True
    elif last_nifty_ex is not None:
        if (now_dt - last_nifty_ex).total_seconds() < DEFAULT_COOLDOWN_BARS * 60.0:
            cd_active = True
    c3_ok = not cd_active

    # Data readiness (includes live staleness guard)
    is_stale_ev = bool(last_ev.get("is_stale", False))
    bar_ts_s = str(last_ev.get("bar_ts", "") or "")[-8:-3] if last_ev.get("bar_ts") else ""
    c4_ok = bool("p_call" in last_ev and "p_put" in last_ev and not is_stale_ev)
    p_call = float(last_ev.get("p_call", 0.0) or 0.0)
    p_put = float(last_ev.get("p_put", 0.0) or 0.0)
    p_best = max(p_call, p_put)
    p_chop = round(max(0.0, 1.0 - p_call - p_put), 4) if c4_ok else 1.0
    sig = int(last_ev.get("sig", 0) or 0)
    c5_ok = sig in (1, 2)

    direction = "CALL" if p_call >= p_put and c4_ok else ("PUT" if c4_ok else "SCANNING")
    setup_lbl = (
        f"{prof['display_name']} — {direction}"
        if c5_ok
        else (f"{prof['display_name']} — Scanning" if c4_ok else f"{prof['display_name']} — Awaiting Data")
    )

    ovf_txt = f" + ITM-1 OVF <= {ovf_max}L" if ovf_max > 0 else ""
    slot_txt = f" (blocked: {raw_slots})" if raw_slots else ""
    checklist = [
        {
            "name": "Market Session Window",
            "desc": f"Opt+VIX active window (09:20 - 15:00 IST){slot_txt}",
            "satisfied": in_window,
            "current": f"{hm_now} IST" + (" [BLOCKED]" if in_blocked else ""),
            "target": "09:20 - 15:00 IST",
        },
        {
            "name": "Expiry Day Gate",
            "desc": "Skip 0-DTE expiry sessions when enabled in profile",
            "satisfied": c2_ok,
            "current": c2_curr,
            "target": "Non-Expiry" if skip_exp else "All Days",
        },
        {
            "name": "Post-Exit Cooldown",
            "desc": f"Minimum {DEFAULT_COOLDOWN_BARS}-minute pause after previous NIFTY exit",
            "satisfied": c3_ok,
            "current": "Cooling Down" if cd_active else "Cleared",
            "target": f">= {DEFAULT_COOLDOWN_BARS}m",
        },
        {
            "name": "Option Chain & VIX Data",
            "desc": "Real-time NIFTY spot + option chain + India VIX features ready",
            "satisfied": c4_ok,
            "current": (f"Ready ({bar_ts_s})" if bar_ts_s else "Ready") if c4_ok else (f"STALE ({last_ev.get('bar_ts','')[:16]})" if is_stale_ev else "Awaiting Eval"),
            "target": "pcr_oi valid",
        },
        {
            "name": f"{prof['display_name']} Gate",
            "desc": f"Ensemble directional probability hurdle (>= {thr_pct})",
            "satisfied": c5_ok,
            "current": f"CE {p_call*100:.1f}% / PE {p_put*100:.1f}%" if c4_ok else "Awaiting Eval",
            "target": f">= {thr_pct}",
        },
        {
            "name": "Barriers & Exit Policy",
            "desc": f"Fixed ATR barriers ({b['t_mult']}x / {b['s_mult']}x atr_5m), horizon {int(b['horizon'])}m, No Trail",
            "satisfied": True,
            "current": f"T={last_ev.get('target_pts', '-')} / SL={last_ev.get('sl_pts', '-')}" if c4_ok else "Profile Ready",
            "target": f"No Trail, {int(b['horizon'])}m max",
        },
        {
            "name": "Sizing & Leg Plan",
            "desc": f"{sizing_mode}, ATM <= {max_lots}L{ovf_txt}, min prem > ₹{MIN_OPTION_PREMIUM:.2f}",
            "satisfied": True,
            "current": f"Equity ₹{float(getattr(daemon, 'equity_available_capital', 0.0) or 0.0):,.0f}",
            "target": f"{sizing_mode} (ATM {max_lots}L{ovf_txt})",
        },
    ]

    sat_count = sum(1 for c in checklist if c.get("satisfied"))
    return {
        "score": round(p_best, 4),
        "prob_pct": f"{p_best*100:.1f}%" if c4_ok else "0.0%",
        "direction": direction,
        "setup": setup_lbl,
        "threshold": thr,
        "threshold_pct": thr_pct,
        "p_bull": round(p_call, 4),
        "p_bear": round(p_put, 4),
        "p_chop": p_chop,
        "is_armed_signal": c5_ok and in_window and c2_ok and c3_ok,
        "checklist": checklist,
        "checklist_satisfied": sat_count,
        "checklist_total": len(checklist),
    }
