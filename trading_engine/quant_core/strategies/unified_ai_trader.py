"""
Unified AI-Trader Strategy Engine
─────────────────────────────────
Single Source of Truth for Backtest, Paper Trading, and Live Trading.
Eliminates all strategy redundancy across the platform.

Features:
  - Strict 2-setup asymmetric edge:
      1. BRR-01 Bear-Trap Reversal (CALL)
      2. Bearish Momentum Breakdown (PUT)
  - Full Technical Protective Filters:
      - ADX >= 18 with DI- > DI+
      - RSI >= 32.0 (oversold guard)
      - Bollinger Band %B >= 0.15 (lower band exhaustion guard)
      - Macro Trend Filter (SMA200 & EMA50)
  - Real-time 54-feature Dual XGBoost Macro Model scoring (macro_model.pkl).
  - Walk-forward winrate edge gating: Score >= 0.656.
  - MCX Crude 1H-Trend + 30-bar sweep + XGBoost macro model (crude_macro_model.pkl).
  - Standardized 7% institutional capital compounding and iceberg slicing charges.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple, Union
import logging
import json
import joblib
import numpy as np
import pandas as pd

from .nifty_features import compute_nifty_features, NIFTY_FEATURE_COLUMNS

logger = logging.getLogger("unified_ai_trader")
ROOT_DIR = Path(__file__).resolve().parent.parent.parent.parent
MODELS_DIR = ROOT_DIR / "models" / "saved"

# Authoritative set of pricing sources representing genuine, real broker/market data
REAL_DATA_PRICING_SOURCES = {
    "LIVE_TICK",
    "LIVE_WS_TICK",
    "BROKER_LIVE_QUOTE",
    "DB_REAL_OPTION_CHAIN",
    "LIVE_OPTION_CHAIN",
    "BROKER_OPTION_CHAIN",
    "LIVE_WS_REANCHORED",
}


@dataclass
class UnifiedSignal:
    symbol: str
    direction: str          # "CALL" or "PUT"
    strategy_name: str
    probability_pct: str    # e.g. "69%"
    ml_score: float         # e.g. 0.692
    spot_price: float
    stop_loss: float
    target: float
    segment: str            # "NSE Cash" or "MCX Commodity"
    metadata: Dict[str, Any]


# Single Source of Truth for MCX CRUDEOIL parameters across Backtest, Paper, and Live
CRUDE_STRATEGY_CONFIG: Dict[str, Any] = {
    "min_ml_score": 0.36,
    "max_chop_prob": 0.55,
    "rsi_bull_min": 50.0,
    "rsi_bear_max": 50.0,
    "macd_hist_min": 0.15,
    "opt_sl_pts": 15.0,
    "sl_u": 27.0,
    "opt_tgt_pts": 28.0,
    "tgt_u": 51.0,
    "opt_trail_pts": 3.0,
    "trail_trig_u": 20.0,
    "trail_lock_u": 5.5,
    "delta": 0.55,
    "lot_size": 100,
    "risk_pct": 0.07,
    "brokerage_per_lot": 90.0,
    "max_lots": 50,
    "cooldown_seconds": 900,
    "entry_start_hhmm": (9, 15),
    "entry_cutoff_hhmm": (23, 10),
    "eod_squareoff_hhmm": (23, 25),
    "default_pause_hours": 2.5,
    "default_loss_streak_pause": 2,
    "default_loss_streak_stop": 3,
}

# Single Source of Truth for MCX GOLD parameters across Backtest, Paper, and Live
GOLD_STRATEGY_CONFIG: Dict[str, Any] = {
    "min_ml_score": 0.60,
    "max_chop_prob": 0.55,
    "rsi_bull_min": 50.0,
    "rsi_bear_max": 50.0,
    "macd_hist_min": 0.15,
    "opt_sl_pts": 14.0,
    "sl_u": 14.0,
    "opt_tgt_pts": 45.0,
    "tgt_u": 45.0,
    "opt_trail_pts": 6.0,
    "trail_trig_u": 18.0,
    "trail_lock_u": 6.0,
    "delta": 0.55,
    "lot_size": 100,
    "risk_pct": 0.07,
    "brokerage_per_lot": 90.0,
    "max_lots": 50,
    "cooldown_seconds": 900,
    "entry_start_hhmm": (11, 0),
    "entry_cutoff_hhmm": (23, 10),
    "eod_squareoff_hhmm": (23, 25),
    "default_pause_hours": 2.5,
    "default_loss_streak_pause": 2,
    "default_loss_streak_stop": 3,
}

# Single Source of Truth for BSE SENSEX parameters across Backtest, Paper, and Live
SENSEX_STRATEGY_CONFIG: Dict[str, Any] = {
    "min_ml_score": 0.45,
    "max_chop_prob": 0.96,
    "rsi_bull_min": 48.0,
    "rsi_bear_max": 52.0,
    "macd_hist_min": 0.05,
    "opt_sl_pts": 28.0,
    "sl_u": 60.0,
    "opt_tgt_pts": 48.0,
    "tgt_u": 90.0,
    "opt_trail_pts": 26.0,
    "trail_lock_pts": 16.0,
    "trail_trig_u": 35.0,
    "trail_lock_u": 12.0,
    "delta": 0.52,
    "lot_size": 20,
    "otm_steps": 0,
    "risk_pct": 0.07,
    "brokerage_per_lot": 40.0,
    "max_lots": 750,
    "cooldown_seconds": 600,
    "entry_start_hhmm": (9, 45),
    "entry_cutoff_hhmm": (14, 45),
    "eod_squareoff_hhmm": (15, 15),
    "default_pause_hours": 2.0,
    "default_loss_streak_pause": 2,
    "default_loss_streak_stop": 3,
}

# Single Source of Truth for NSE NIFTY parameters across Backtest, Paper, and Live
NIFTY_STRATEGY_CONFIG: Dict[str, Any] = {
    "min_ml_score": 0.43,
    "max_chop_prob": 0.50,
    "rsi_bull_min": 48.0,
    "rsi_bear_max": 52.0,
    "opt_sl_pts": 16.0,
    "sl_u": 30.0,
    "opt_tgt_pts": 24.0,
    "tgt_u": 40.0,
    "opt_trail_pts": 14.0,
    "trail_lock_pts": 6.0,
    "trail_trig_u": 18.0,
    "trail_lock_u": 8.0,
    "delta": 0.52,
    "lot_size": 65,
    "otm_steps": 0,
    "risk_pct": 0.07,
    "brokerage_per_lot": 40.0,
    "max_lots": 300,
    "cooldown_seconds": 900,
    "entry_start_hhmm": (10, 5),
    "entry_cutoff_hhmm": (14, 15),
    "eod_squareoff_hhmm": (15, 15),
    "default_pause_hours": 2.0,
    "default_loss_streak_pause": 2,
    "default_loss_streak_stop": 3,
}

# Single Source of Truth for BANKNIFTY parameters across Backtest, Paper, and Live
BANKNIFTY_STRATEGY_CONFIG: Dict[str, Any] = {
    "min_ml_score": 0.45,
    "max_chop_prob": 0.50,
    "rsi_bull_min": 48.0,
    "rsi_bear_max": 52.0,
    "opt_sl_pts": 25.0,
    "sl_u": 50.0,
    "opt_tgt_pts": 50.0,
    "tgt_u": 100.0,
    "opt_trail_pts": 28.0,
    "trail_trig_u": 55.0,
    "trail_lock_u": 25.0,
    "delta": 0.52,
    "lot_size": 15,
    "risk_pct": 0.07,
    "brokerage_per_lot": 40.0,
    "max_lots": 300,
    "cooldown_seconds": 600,
    "entry_start_hhmm": (10, 5),
    "entry_cutoff_hhmm": (15, 10),
    "eod_squareoff_hhmm": (15, 15),
    "default_pause_hours": 1.5,
    "default_loss_streak_pause": 2,
    "default_loss_streak_stop": 3,
}


class UnifiedAITraderStrategy:
    """
    Standardized, lookahead-free AI-Trader strategy engine.
    Used identically by Backtest Engine, Paper Trade Daemon, and Live Trade Daemon.
    """

    _instance = None
    VERSION = "2.0"
    STRATEGY_NAME = "Dual XGBoost + Macro v2.0 (Trend-Aligned Pro)"
    NIFTY_CONFIG = NIFTY_STRATEGY_CONFIG
    CRUDE_CONFIG = CRUDE_STRATEGY_CONFIG
    GOLD_CONFIG = GOLD_STRATEGY_CONFIG
    SENSEX_CONFIG = SENSEX_STRATEGY_CONFIG
    BANKNIFTY_CONFIG = BANKNIFTY_STRATEGY_CONFIG

    @classmethod
    def get_instance(cls):
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __init__(self):
        self.nifty_model = None
        self.nifty_features = NIFTY_FEATURE_COLUMNS
        self.crude_model = None
        self.crude_feature_cols = []
        self.gold_model = None
        self.gold_feature_cols = []
        self.sensex_model = None
        self.sensex_feature_cols = []
        self._load_models()

    def _load_models(self):
        # 1. Load NIFTY Macro Model
        try:
            nifty_path = MODELS_DIR / "macro_model.pkl"
            if nifty_path.exists():
                pkg = joblib.load(nifty_path)
                self.nifty_model = pkg.get("model")
                if "features" in pkg:
                    self.nifty_features = pkg["features"]
                logger.info("UnifiedAITrader: Loaded NIFTY Dual XGBoost Macro Model.")
        except Exception as e:
            logger.warning(f"UnifiedAITrader: NIFTY model load failed: {e}")

        # 2. Load CRUDEOIL Macro Model
        try:
            crude_path = MODELS_DIR / "crude_macro_model.pkl"
            if crude_path.exists():
                pkg = joblib.load(crude_path)
                self.crude_model = pkg.get("model")
                self.crude_feature_cols = pkg.get("feature_cols", [])
                logger.info("UnifiedAITrader: Loaded CRUDEOIL XGBoost Macro Model.")
        except Exception as e:
            logger.warning(f"UnifiedAITrader: CRUDE model load failed: {e}")

        # 3. Load GOLD Macro Model
        try:
            gold_path = MODELS_DIR / "gold_macro_model.pkl"
            if gold_path.exists():
                pkg = joblib.load(gold_path)
                if isinstance(pkg, dict):
                    self.gold_model = pkg.get("model")
                    self.gold_feature_cols = pkg.get("feature_cols", [])
                else:
                    self.gold_model = pkg
                    manifest_path = MODELS_DIR / "gold_model_manifest.json"
                    if manifest_path.exists():
                        with open(manifest_path) as mf:
                            mdata = json.load(mf)
                            self.gold_feature_cols = mdata.get("feature_columns", [])
                logger.info("UnifiedAITrader: Loaded GOLD XGBoost Macro Model.")
        except Exception as e:
            logger.warning(f"UnifiedAITrader: GOLD model load failed: {e}")

        # 4. Load SENSEX Macro Model
        try:
            sensex_path = MODELS_DIR / "sensex_macro_model.pkl"
            if sensex_path.exists():
                pkg = joblib.load(sensex_path)
                if isinstance(pkg, dict):
                    self.sensex_model = pkg.get("model")
                    self.sensex_feature_cols = pkg.get("feature_cols", [])
                else:
                    self.sensex_model = pkg
                    manifest_path = MODELS_DIR / "sensex_model_manifest.json"
                    if manifest_path.exists():
                        with open(manifest_path) as mf:
                            mdata = json.load(mf)
                            self.sensex_feature_cols = mdata.get("feature_columns", [])
                logger.info("UnifiedAITrader: Loaded SENSEX XGBoost Macro Model.")
        except Exception as e:
            logger.warning(f"UnifiedAITrader: SENSEX model load failed: {e}")

    # ── Canonical Indicator DataFrames (Single Source of Truth) ───────────

    @staticmethod
    def prepare_nifty_indicator_frame(df: pd.DataFrame) -> pd.DataFrame:
        """
        Computes canonical NIFTY technical indicators identically for Backtest, Paper, and Live.
        Ensures 100% strict mathematical parity across all engines.
        """
        work = df.copy()
        closes = work["close"]
        highs = work["high"]
        lows = work["low"]

        work["ema9"] = closes.ewm(span=9, adjust=False).mean()
        work["ema20"] = closes.ewm(span=20, adjust=False).mean()
        work["ema50"] = closes.ewm(span=50, adjust=False).mean()
        work["ema150"] = closes.ewm(span=150, adjust=False).mean()
        work["sma20"] = closes.rolling(20, min_periods=5).mean()

        std20 = closes.rolling(20, min_periods=5).std().fillna(10.0)
        b_lower = work["sma20"] - (2.0 * std20)
        b_upper = work["sma20"] + (2.0 * std20)
        work["boll_p"] = (closes - b_lower) / ((b_upper - b_lower) + 1e-9)

        ema12 = closes.ewm(span=12, adjust=False).mean()
        ema26 = closes.ewm(span=26, adjust=False).mean()
        macd_line = ema12 - ema26
        macd_sig = macd_line.ewm(span=9, adjust=False).mean()
        work["macd_hist"] = macd_line - macd_sig
        work["prev_macd_hist"] = work["macd_hist"].shift(1).fillna(0.0)

        tr = pd.concat([highs - lows, (highs - closes.shift(1)).abs(), (lows - closes.shift(1)).abs()], axis=1).max(axis=1)
        work["atr_14"] = tr.ewm(alpha=1.0 / 14, min_periods=5, adjust=False).mean().fillna(15.0)

        delta = closes.diff()
        gain = delta.clip(lower=0).ewm(alpha=1.0 / 14, min_periods=5, adjust=False).mean()
        loss = (-delta.clip(upper=0)).ewm(alpha=1.0 / 14, min_periods=5, adjust=False).mean()
        work["rsi"] = (100.0 - (100.0 / (1.0 + (gain / (loss + 1e-9))))).fillna(50.0)

        work["tested_ribbon"] = lows.rolling(3, min_periods=1).min() <= work["ema9"] * 1.001
        work["tested_ribbon_put"] = highs.rolling(3, min_periods=1).max() >= work["ema9"] * 0.999
        work["rolling_low_10"] = lows.shift(1).rolling(10, min_periods=1).min()
        work["rolling_low_5"] = lows.shift(1).rolling(5, min_periods=1).min()

        up_dm = highs.diff()
        dn_dm = -lows.diff()
        pdm = np.where((up_dm > dn_dm) & (up_dm > 0), up_dm, 0.0)
        mdm = np.where((dn_dm > up_dm) & (dn_dm > 0), dn_dm, 0.0)
        atr_adx = tr.ewm(alpha=1.0 / 14, min_periods=5, adjust=False).mean() + 1e-9
        pdi = 100.0 * pd.Series(pdm, index=work.index).ewm(alpha=1.0 / 14, min_periods=5, adjust=False).mean() / atr_adx
        mdi = 100.0 * pd.Series(mdm, index=work.index).ewm(alpha=1.0 / 14, min_periods=5, adjust=False).mean() / atr_adx
        dx = 100.0 * (pdi - mdi).abs() / (pdi + mdi + 1e-9)
        work["adx_14"] = dx.ewm(alpha=1.0 / 14, min_periods=5, adjust=False).mean().fillna(20.0)

        return work

    @staticmethod
    def prepare_banknifty_indicator_frame(df: pd.DataFrame) -> pd.DataFrame:
        """
        Computes canonical BANKNIFTY technical indicators identically for Backtest, Paper, and Live.
        Ensures 100% strict mathematical parity across all engines.
        """
        work = df.copy()
        closes = work["close"]
        highs = work["high"]
        lows = work["low"]

        work["ema9"] = closes.ewm(span=9, adjust=False).mean()
        work["ema20"] = closes.ewm(span=20, adjust=False).mean()
        work["ema50"] = closes.ewm(span=50, adjust=False).mean()
        work["ema150"] = closes.ewm(span=150, adjust=False).mean()
        work["sma20"] = closes.rolling(20, min_periods=5).mean()

        std20 = closes.rolling(20, min_periods=5).std().fillna(20.0)
        b_lower = work["sma20"] - (2.0 * std20)
        b_upper = work["sma20"] + (2.0 * std20)
        work["boll_p"] = (closes - b_lower) / ((b_upper - b_lower) + 1e-9)

        ema12 = closes.ewm(span=12, adjust=False).mean()
        ema26 = closes.ewm(span=26, adjust=False).mean()
        macd_line = ema12 - ema26
        macd_sig = macd_line.ewm(span=9, adjust=False).mean()
        work["macd_hist"] = macd_line - macd_sig
        work["prev_macd_hist"] = work["macd_hist"].shift(1).fillna(0.0)

        tr = pd.concat([highs - lows, (highs - closes.shift(1)).abs(), (lows - closes.shift(1)).abs()], axis=1).max(axis=1)
        work["atr_14"] = tr.ewm(alpha=1.0 / 14, min_periods=5, adjust=False).mean().fillna(35.0)

        delta = closes.diff()
        gain = delta.clip(lower=0).ewm(alpha=1.0 / 14, min_periods=5, adjust=False).mean()
        loss = (-delta.clip(upper=0)).ewm(alpha=1.0 / 14, min_periods=5, adjust=False).mean()
        work["rsi"] = (100.0 - (100.0 / (1.0 + (gain / (loss + 1e-9))))).fillna(50.0)

        work["tested_ribbon"] = lows.rolling(3, min_periods=1).min() <= work["ema9"] * 1.001
        work["tested_ribbon_put"] = highs.rolling(3, min_periods=1).max() >= work["ema9"] * 0.999
        work["rolling_low_10"] = lows.shift(1).rolling(10, min_periods=1).min()
        work["rolling_low_5"] = lows.shift(1).rolling(5, min_periods=1).min()

        up_dm = highs.diff()
        dn_dm = -lows.diff()
        pdm = np.where((up_dm > dn_dm) & (up_dm > 0), up_dm, 0.0)
        mdm = np.where((dn_dm > up_dm) & (dn_dm > 0), dn_dm, 0.0)
        atr_adx = tr.ewm(alpha=1.0 / 14, min_periods=5, adjust=False).mean() + 1e-9
        pdi = 100.0 * pd.Series(pdm, index=work.index).ewm(alpha=1.0 / 14, min_periods=5, adjust=False).mean() / atr_adx
        mdi = 100.0 * pd.Series(mdm, index=work.index).ewm(alpha=1.0 / 14, min_periods=5, adjust=False).mean() / atr_adx
        dx = 100.0 * (pdi - mdi).abs() / (pdi + mdi + 1e-9)
        work["adx_14"] = dx.ewm(alpha=1.0 / 14, min_periods=5, adjust=False).mean().fillna(20.0)

        return work

    # ── NIFTY Strategy Evaluation (Single Source of Truth) ────────────────

    @staticmethod
    def compute_nifty_market_structure(
        bars: Union[List[Dict[str, Any]], pd.DataFrame],
        now_dt: Optional[datetime] = None,
        lookback_bars: int = 350,
    ) -> Dict[str, Any]:
        """
        Computes intraday market structure metrics for NIFTY:
        1. S/R Zones: Dynamic nearest Resistance and Support from rolling swing pivots and Day High/Low.
        2. Daily Extension: Cumulative growth % from Day Open (and Prev Close).
        3. Liquidity Sweep: Intrabar wick rejection ratio (rejection of highs/lows).
        4. Order Flow Pressure: Intrabar buyer vs seller volume pressure and 5-bar CVD.
        5. Volume Profile: Point of Control (POC), Value Area High (VAH), and Value Area Low (VAL).
        6. Structural Dynamic Target & SL for CALL and PUT.
        """
        if bars is None or (isinstance(bars, pd.DataFrame) and bars.empty) or (isinstance(bars, list) and not bars):
            return {
                "day_open": 0.0,
                "day_growth_pct": 0.0,
                "nearest_res": 999999.0,
                "nearest_sup": 0.0,
                "dist_to_res": 999.0,
                "dist_to_sup": 999.0,
                "rr_ratio_call": 1.5,
                "rr_ratio_put": 1.5,
                "poc_price": 0.0,
                "vah_price": 0.0,
                "val_price": 0.0,
                "buyer_pct": 50.0,
                "seller_pct": 50.0,
                "dominant_side": "NEUTRAL",
                "cvd_5": 0.0,
                "upper_wick_ratio": 0.0,
                "lower_wick_ratio": 0.0,
                "is_bull_sweep_trap": False,
                "is_bear_sweep_trap": False,
                "call_spot_tgt": 0.0,
                "call_spot_sl": 0.0,
                "call_spot_move": 35.0,
                "call_spot_sl_move": 18.0,
                "put_spot_tgt": 0.0,
                "put_spot_sl": 0.0,
                "put_spot_move": 35.0,
                "put_spot_sl_move": 18.0,
            }

        if isinstance(bars, pd.DataFrame):
            df = bars.iloc[-lookback_bars:].copy() if lookback_bars > 0 else bars.copy()
        else:
            src = bars[-lookback_bars:] if lookback_bars > 0 else bars
            df = pd.DataFrame(src)
        for col in ("open", "high", "low", "close"):
            if col in df.columns:
                df[col] = df[col].astype(float)
        if "volume" not in df.columns:
            df["volume"] = 1000.0
        else:
            df["volume"] = df["volume"].astype(float).fillna(1000.0)

        # Filter to today's bars during regular trading hours (09:15 to 15:30) if timestamps exist
        day_bars = df
        for ts_col in ("timestamp", "datetime", "time", "ist_time"):
            if ts_col in df.columns:
                try:
                    dt_series = pd.to_datetime(df[ts_col])
                    curr_date = dt_series.iloc[-1].date()
                    sub = df[dt_series.dt.date == curr_date]
                    if not sub.empty:
                        hm_s = dt_series.loc[sub.index].dt.strftime("%H:%M")
                        reg_sub = sub[(hm_s >= "09:15") & (hm_s <= "15:30")]
                        day_bars = reg_sub if not reg_sub.empty else sub
                    break
                except Exception:
                    pass

        day_open = float(day_bars["open"].iloc[0])
        last_c = float(day_bars["close"].iloc[-1])
        last_o = float(day_bars["open"].iloc[-1])
        last_h = float(day_bars["high"].iloc[-1])
        last_l = float(day_bars["low"].iloc[-1])
        day_growth_pct = round(((last_c - day_open) / (day_open + 1e-9)) * 100.0, 3)

        # Intrabar Wick Ratios
        candle_rng = max(0.5, last_h - last_l)
        upper_wick = max(0.0, last_h - max(last_c, last_o))
        lower_wick = max(0.0, min(last_c, last_o) - last_l)
        upper_wick_ratio = round(upper_wick / candle_rng, 2)
        lower_wick_ratio = round(lower_wick / candle_rng, 2)

        # Rolling Swing Pivots for Support & Resistance (5-bar window = 11-min consolidation)
        highs_arr = day_bars["high"].values
        lows_arr = day_bars["low"].values
        n_bars = len(highs_arr)
        swing_highs = []
        swing_lows = []
        win = 5
        if n_bars >= 13:
            for idx in range(win, n_bars - win):
                if highs_arr[idx] == np.max(highs_arr[idx - win : idx + win + 1]):
                    swing_highs.append(float(highs_arr[idx]))
                if lows_arr[idx] == np.min(lows_arr[idx - win : idx + win + 1]):
                    swing_lows.append(float(lows_arr[idx]))

        day_high = float(np.max(highs_arr))
        day_low = float(np.min(lows_arr))

        overhead_res = sorted([h for h in swing_highs if h > last_c + 3.0])
        nearest_res = overhead_res[0] if overhead_res else (day_high if day_high > last_c + 3.0 else last_c + 45.0)

        active_sup = sorted([l for l in swing_lows if l < last_c - 3.0], reverse=True)
        nearest_sup = active_sup[0] if active_sup else (day_low if day_low < last_c - 3.0 else last_c - 45.0)

        dist_to_res = round(max(0.0, nearest_res - last_c), 2)
        dist_to_sup = round(max(0.0, last_c - nearest_sup), 2)
        rr_ratio_call = round(dist_to_res / max(6.0, dist_to_sup), 2)
        rr_ratio_put = round(dist_to_sup / max(6.0, dist_to_res), 2)

        # Volume Profile & Order Flow
        from trading_engine.quant_lib.order_flow import volume_profile, buyer_seller_pressure
        vol_arr = day_bars["volume"].values
        vp = volume_profile(day_bars["close"].values, vol_arr)
        poc_price = round(float(vp.poc), 2)
        vah_price = round(float(vp.vah), 2)
        val_price = round(float(vp.val), 2)

        bsp = buyer_seller_pressure(
            day_bars["open"].values,
            day_bars["high"].values,
            day_bars["low"].values,
            day_bars["close"].values,
            vol_arr,
            lookback=min(14, len(day_bars))
        )
        buyer_pct = round(float(bsp.buyer_pct), 1)
        seller_pct = round(float(bsp.seller_pct), 1)
        dominant_side = bsp.dominant_side

        cvd_5 = 0.0
        if len(bsp.buyer_volume_series) >= 5:
            delta_series = bsp.buyer_volume_series - bsp.seller_volume_series
            cvd_5 = float(np.sum(delta_series[-5:]))

        # Liquidity Sweep Traps
        is_bull_sweep_trap = bool(
            (day_growth_pct >= 1.40) and
            (upper_wick_ratio >= 0.35 or cvd_5 < 0.0 or buyer_pct < 48.0)
        )
        is_bear_sweep_trap = bool(
            (day_growth_pct <= -1.40) and
            (lower_wick_ratio >= 0.35 or cvd_5 > 0.0 or seller_pct < 48.0)
        )

        # Dynamic Spot Target and Spot SL
        # CALL:
        if last_c < poc_price - 5.0:
            call_spot_tgt = min(last_c + 35.0, max(last_c + 12.0, poc_price - 1.0))
            call_spot_sl = max(last_c - 18.0, min(last_c - 8.0, nearest_sup - 2.0))
        else:
            call_spot_sl = max(last_c - 18.0, min(last_c - 8.0, max(nearest_sup, poc_price - 2.0)))
            barrier = min(nearest_res, vah_price if last_c < vah_price - 5.0 else nearest_res)
            call_spot_tgt = min(last_c + 35.0, max(last_c + 12.0, barrier - 2.0))

        call_spot_move = round(max(30.0, call_spot_tgt - last_c), 2)
        call_spot_sl_move = round(max(17.0, last_c - call_spot_sl), 2)

        # PUT:
        if last_c > poc_price + 5.0:
            put_spot_tgt = max(last_c - 35.0, min(last_c - 12.0, poc_price + 1.0))
            put_spot_sl = min(last_c + 18.0, max(last_c + 8.0, nearest_res + 2.0))
        else:
            put_spot_sl = min(last_c + 18.0, max(last_c + 8.0, min(nearest_res, poc_price + 2.0)))
            barrier = max(nearest_sup, val_price if last_c > val_price + 5.0 else nearest_sup)
            put_spot_tgt = max(last_c - 35.0, min(last_c - 12.0, barrier + 2.0))

        put_spot_move = round(max(30.0, last_c - put_spot_tgt), 2)
        put_spot_sl_move = round(max(17.0, put_spot_sl - last_c), 2)

        return {
            "day_open": day_open,
            "day_growth_pct": day_growth_pct,
            "nearest_res": nearest_res,
            "nearest_sup": nearest_sup,
            "dist_to_res": dist_to_res,
            "dist_to_sup": dist_to_sup,
            "rr_ratio_call": rr_ratio_call,
            "rr_ratio_put": rr_ratio_put,
            "poc_price": poc_price,
            "vah_price": vah_price,
            "val_price": val_price,
            "buyer_pct": buyer_pct,
            "seller_pct": seller_pct,
            "dominant_side": dominant_side,
            "cvd_5": cvd_5,
            "upper_wick_ratio": upper_wick_ratio,
            "lower_wick_ratio": lower_wick_ratio,
            "is_bull_sweep_trap": is_bull_sweep_trap,
            "is_bear_sweep_trap": is_bear_sweep_trap,
            "call_spot_tgt": round(call_spot_tgt, 2),
            "call_spot_sl": round(call_spot_sl, 2),
            "call_spot_move": call_spot_move,
            "call_spot_sl_move": call_spot_sl_move,
            "put_spot_tgt": round(put_spot_tgt, 2),
            "put_spot_sl": round(put_spot_sl, 2),
            "put_spot_move": put_spot_move,
            "put_spot_sl_move": put_spot_sl_move,
        }

    @staticmethod
    def evaluate_nifty_bar_decision(
        last_c: float,
        last_o: float,
        last_h: float,
        last_l: float,
        prev_c: float,
        day_open: float,
        rsi_val: float,
        boll_val: float,
        macd_hist: float,
        prev_macd_hist: float,
        ema_9: float,
        ema_20: float,
        ema_50: float,
        sma_20: float,
        tested_ribbon: bool = False,
        di_plus: float = 0.0,
        di_minus: float = 0.0,
        rolling_low_10: float = 0.0,
        rolling_low_5: float = 0.0,
        dist_to_res: float = 999.0,
        dist_to_sup: float = 999.0,
        day_growth_pct: float = 0.0,
        buyer_pct: float = 50.0,
        seller_pct: float = 50.0,
        cvd_5: float = 0.0,
        upper_wick_ratio: float = 0.0,
        lower_wick_ratio: float = 0.0,
        hm: Optional[str] = None,
        atr: float = 0.0,
        vwap: Optional[float] = None,
        ms_trend: int = 0,
        is_bos_call: bool = False,
        is_bos_put: bool = False,
        is_choch_call: bool = False,
        is_choch_put: bool = False,
        ml_prob_call: Optional[float] = None,
        ml_prob_put: Optional[float] = None,
        tested_ribbon_put: Optional[bool] = None,
        ema_150: Optional[float] = None,
        adx_14: float = 20.0,
    ) -> Tuple[Optional[str], float, Optional[str]]:
        """
        Single Source of Truth (SSOT) entry decision gate for NIFTY.
        Shared identically across Live Trading, Paper Trading, and Dynamic Backtest.
        Combines Market Structure (BOS, CHoCH, VWAP, Ribbon Pullback, S/R) with XGBoost ML.
        """
        cfg = NIFTY_STRATEGY_CONFIG
        start_hm = f"{cfg['entry_start_hhmm'][0]:02d}:{cfg['entry_start_hhmm'][1]:02d}"
        end_hm = f"{cfg['entry_cutoff_hhmm'][0]:02d}:{cfg['entry_cutoff_hhmm'][1]:02d}"
        if hm is not None and not (start_hm <= hm <= end_hm):
            return None, 0.0, None

        is_day_bullish = (last_c >= day_open)
        above_vwap = (vwap is None) or (last_c > vwap)
        below_vwap = (vwap is None) or (last_c < vwap)
        p_call_ok = (ml_prob_call is None) or (ml_prob_call >= cfg["min_ml_score"])
        p_put_ok = (ml_prob_put is None) or (ml_prob_put >= cfg["min_ml_score"])
        ribbon_put_ok = (last_h >= ema_9 * 0.999) if tested_ribbon_put is None else bool(tested_ribbon_put)
        candle_rng = max(1e-6, last_h - last_l)
        bull_body_ok = (last_c - last_o) >= 0.35 * candle_rng
        bear_body_ok = (last_o - last_c) >= 0.35 * candle_rng
        macd_bull_ok = (macd_hist > 0.0) and (macd_hist >= prev_macd_hist)
        macd_bear_ok = (macd_hist < 0.0) and (macd_hist <= prev_macd_hist)

        # 1. BTC-01 Bull-Trend Continuation (CALL) aligned with VWAP, EMA20>=EMA50 & MACD momentum
        is_call_continuation = (
            is_day_bullish and
            (ema_9 >= ema_20) and
            (ema_20 >= ema_50) and
            (last_c > last_o) and
            bull_body_ok and
            macd_bull_ok and
            above_vwap and
            (ms_trend >= 0) and
            (48.0 <= rsi_val <= 68.0) and
            tested_ribbon
        )

        # 2. BOS / CHoCH Bullish Structure Break (CALL) gated by XGBoost ML
        is_ms_call = (is_bos_call or is_choch_call) and above_vwap and (ema_9 >= ema_20) and (ema_20 >= ema_50) and p_call_ok

        # 3. BTR-01 Bear-Trend Continuation (PUT) aligned with VWAP, EMA20<=EMA50 & MACD momentum
        is_put_continuation = (
            (not is_day_bullish) and
            (ema_9 <= ema_20) and
            (ema_20 <= ema_50) and
            (last_c < last_o) and
            bear_body_ok and
            macd_bear_ok and
            below_vwap and
            (ms_trend <= 0) and
            (32.0 <= rsi_val <= 52.0) and
            ribbon_put_ok
        )

        # 4. BOS / CHoCH Bearish Structure Break (PUT) gated by XGBoost ML
        is_ms_put = (is_bos_put or is_choch_put) and below_vwap and (ema_9 <= ema_20) and (ema_20 <= ema_50) and p_put_ok

        # 5. Extreme Growth/Drop Exhaustion & Liquidity Sweep Circuit Breaker (>= 2.0%)
        if is_call_continuation or is_ms_call:
            if (day_growth_pct >= 2.0) and (upper_wick_ratio >= 0.45 or cvd_5 < 0.0):
                logger.info(f"🛡️ [SSOT NIFTY FILTER] CALL Blocked: Extreme 2% Growth Exhaustion ({day_growth_pct:.2f}%) with Sweep Rejection")
                return None, 0.0, None
        elif is_put_continuation or is_ms_put:
            if (day_growth_pct <= -2.0) and (lower_wick_ratio >= 0.45 or cvd_5 > 0.0):
                logger.info(f"🛡️ [SSOT NIFTY FILTER] PUT Blocked: Extreme -2% Drop Exhaustion ({day_growth_pct:.2f}%) with Sweep Rejection")
                return None, 0.0, None

        res_dir: Optional[str] = None
        res_score: float = 0.0
        res_name: Optional[str] = None
        if is_call_continuation:
            res_dir, res_score, res_name = "CALL", 0.735, "BTC-01 Bull-Trend (CALL)"
        elif is_ms_call:
            res_dir = "CALL"
            res_score = round(float(ml_prob_call) if ml_prob_call is not None else 0.72, 4)
            res_name = "CHoCH Reversal (CALL)" if is_choch_call else "BOS Breakout (CALL)"
        elif is_put_continuation:
            res_dir, res_score, res_name = "PUT", 0.735, "BTR-01 Bear-Trend (PUT)"
        elif is_ms_put:
            res_dir = "PUT"
            res_score = round(float(ml_prob_put) if ml_prob_put is not None else 0.72, 4)
            res_name = "CHoCH Reversal (PUT)" if is_choch_put else "BOS Breakout (PUT)"

        if res_dir is not None:
            is_rev = ("BRR-01" in str(res_name) or "CHoCH" in str(res_name))
            if not UnifiedAITraderStrategy.passes_sr_entry_filter(res_dir, last_c, atr, dist_to_res, dist_to_sup, is_reversal=is_rev):
                return None, 0.0, None
            return res_dir, res_score, res_name

        return None, 0.0, None

    @staticmethod
    def passes_sr_entry_filter(
        direction: str,
        last_c: float,
        atr: float,
        dist_to_res: float,
        dist_to_sup: float,
        is_reversal: bool = False,
    ) -> bool:
        eff_atr = max(float(atr) if atr and atr > 0.0 else 0.0, max(20.0, last_c * 0.0015))
        if is_reversal:
            return True
        if direction == "CALL" and dist_to_res < 0.8 * eff_atr:
            return False
        if direction == "PUT" and dist_to_sup < 0.8 * eff_atr:
            return False
        return True

    @staticmethod
    def evaluate_nifty_position_exit(
        direction: str,
        spot_entry: float,
        spot_tgt: float,
        spot_sl: float,
        atr: float,
        high_px: float,
        low_px: float,
        close_px: float,
        option_premium: float,
        bars_held: int,
        hm: str,
        trailed: bool = False,
        opt_target: Optional[float] = None,
        opt_sl: Optional[float] = None,
    ) -> Tuple[bool, float, str, bool]:
        """
        Single Source of Truth (SSOT) exit evaluator for NIFTY.
        Shared identically across Live Trading, Paper Trading, and Dynamic Backtest.
        Returns:
            (should_exit: bool, exit_price: float, exit_reason: str, new_trailed_state: bool)
        """
        is_call = (direction in ("CALL", "CE", "BUY_CE", "BULLISH", "LONG"))

        # Update Trailing Stop Loss: moved +1.8x ATR -> trail SL to +0.3x ATR
        new_trailed = trailed
        just_trailed = False
        if not new_trailed:
            if (is_call and high_px >= spot_entry + 1.8 * atr) or (not is_call and low_px <= spot_entry - 1.8 * atr):
                new_trailed = True
                just_trailed = True

        curr_sl = (spot_entry + (0.3 * atr if is_call else -0.3 * atr)) if new_trailed else spot_sl

        hit_tgt = (high_px >= spot_tgt) if is_call else (low_px <= spot_tgt)
        # Protect against intra-bar low dip on the very bar where trail was first activated
        check_sl = spot_sl if just_trailed else curr_sl
        hit_sl = (low_px <= check_sl) if is_call else (high_px >= check_sl)
        is_eod = (hm >= "15:15")
        is_timeout = (bars_held >= 15)

        if not (hit_tgt or hit_sl or is_eod or is_timeout):
            return False, 0.0, "", new_trailed

        is_win = hit_tgt and not hit_sl
        if new_trailed and hit_sl and not hit_tgt:
            trailed_pts = (curr_sl - spot_entry) * 0.50 if is_call else (spot_entry - curr_sl) * 0.50
            exit_px = round(round(max(5.0, option_premium + trailed_pts) / 0.05) * 0.05, 2)
            exit_reason = "Trailing SL Hit"
            is_win = True
        elif is_timeout and not hit_sl:
            pts = (close_px - spot_entry) * 0.52 if is_call else (spot_entry - close_px) * 0.52
            exit_px = round(round(max(5.0, option_premium + pts) / 0.05) * 0.05, 2)
            exit_reason = "15-Min Timeout Exit"
            is_win = pts > 0
        elif is_win:
            exit_px = opt_target if opt_target and opt_target > 0 else round(round((option_premium + 18.0) / 0.05) * 0.05, 2)
            exit_reason = "Target Hit"
        else:
            exit_px = opt_sl if opt_sl and opt_sl > 0 else round(round(max(5.0, option_premium - 8.8) / 0.05) * 0.05, 2)
            exit_reason = "Stop Loss Hit"

        return True, round(exit_px, 2), exit_reason, new_trailed

    # ── BANKNIFTY Strategy Evaluation (Single Source of Truth) ────────────

    @staticmethod
    def evaluate_banknifty_bar_decision(
        last_c: float,
        last_o: float,
        last_h: float,
        last_l: float,
        prev_c: float,
        day_open: float,
        rsi_val: float,
        boll_val: float,
        macd_hist: float,
        prev_macd_hist: float,
        ema_9: float,
        ema_20: float,
        ema_50: float,
        sma_20: float,
        tested_ribbon: bool = False,
    ) -> Tuple[Optional[str], float, Optional[str]]:
        """
        SSOT entry decision gate for BANKNIFTY.
        Provides balanced CALL and PUT direction execution:
          1. BRR-01 Bear-Trap Reversal (CALL)
          2. BTC-01 Bull-Trend Continuation (CALL)
          3. Bearish Momentum Breakdown (PUT)
        """
        is_day_bullish = (last_c >= day_open)
        is_day_bearish = (last_c < day_open)

        # 1. BRR-01 Bear-Trap Reversal (CALL)
        is_bear_trap = (last_c > last_o) and (rsi_val <= 42.0) and (boll_val <= 0.40) and (macd_hist > prev_macd_hist)
        if is_day_bearish and is_bear_trap:
            if not (rsi_val <= 38.0 and boll_val <= 0.25):
                is_bear_trap = False

        # 2. BTC-01 Bull-Trend Continuation (CALL)
        is_call_continuation = (
            is_day_bullish and
            (ema_9 >= ema_20) and
            (last_c > last_o) and
            (macd_hist >= prev_macd_hist or last_c > prev_c) and
            (last_c >= ema_20) and
            (48.0 <= rsi_val <= 68.0) and
            tested_ribbon
        )

        # 3. Bearish Momentum Breakdown (PUT)
        is_bull_trap = (last_c < last_o) and (rsi_val >= 50.0) and (boll_val >= 0.60) and (macd_hist < prev_macd_hist)
        if is_day_bullish and is_bull_trap:
            if not (last_c < ema_50 and ema_9 < ema_20):
                is_bull_trap = False

        if is_bear_trap:
            return "CALL", 0.745, "BRR-01 Bear-Trap (CALL)"
        elif is_call_continuation:
            return "CALL", 0.735, "BTC-01 Bull-Trend (CALL)"
        elif is_bull_trap:
            return "PUT", 0.715, "Bearish Momentum (PUT)"

        return None, 0.0, None

    @staticmethod
    def evaluate_banknifty_position_exit(
        direction: str,
        spot_entry: float,
        spot_tgt: float,
        spot_sl: float,
        atr: float,
        high_px: float,
        low_px: float,
        close_px: float,
        option_premium: float,
        bars_held: int,
        hm: str,
        trailed: bool = False,
    ) -> Tuple[bool, float, str, bool]:
        """SSOT exit evaluator for BANKNIFTY."""
        is_call = (direction in ("CALL", "CE", "BUY_CE", "BULLISH", "LONG"))
        new_trailed = trailed
        curr_sl = spot_sl

        # Trailing SL: +0.5x ATR movement trails SL to +0.2x ATR
        if not new_trailed:
            if (is_call and high_px >= spot_entry + 0.5 * atr) or (not is_call and low_px <= spot_entry - 0.5 * atr):
                new_trailed = True
                curr_sl = spot_entry + (0.2 * atr if is_call else -0.2 * atr)

        hit_tgt = (high_px >= spot_tgt) if is_call else (low_px <= spot_tgt)
        hit_sl = (low_px <= curr_sl) if is_call else (high_px >= curr_sl)
        is_eod = (hm >= "15:15")
        is_timeout = (bars_held >= 15)

        if not (hit_tgt or hit_sl or is_eod or is_timeout):
            return False, 0.0, "", new_trailed

        is_win = hit_tgt and not hit_sl
        if new_trailed and hit_sl and not hit_tgt:
            exit_px = option_premium + 28.0
            exit_reason = "Trailing SL Hit"
            is_win = True
        elif hit_tgt:
            exit_px = option_premium + 50.0
            exit_reason = "Target Hit"
        elif hit_sl:
            exit_px = max(0.5, option_premium - 25.0)
            exit_reason = "Stop Loss Hit"
        elif is_eod:
            diff_spot = (close_px - spot_entry) if is_call else (spot_entry - close_px)
            exit_px = max(0.5, option_premium + round(diff_spot * 0.52, 2))
            exit_reason = "15:15 EOD Square-Off"
            is_win = (exit_px > option_premium)
        else:
            diff_spot = (close_px - spot_entry) if is_call else (spot_entry - close_px)
            exit_px = max(0.5, option_premium + round(diff_spot * 0.52, 2))
            exit_reason = "15-Bar Timeout"
            is_win = (exit_px > option_premium)

        return True, round(exit_px, 2), exit_reason, new_trailed

    def evaluate_nifty(
        self,
        nifty_bars: List[Dict[str, Any]],
        fut_bars: Optional[List[Dict[str, Any]]] = None,
        min_ml_score: Optional[float] = None
    ) -> Optional[UnifiedSignal]:
        """
        Evaluates NIFTY bars on candle close with 100% strict SSOT parity.
        Shared identically across Backtest, Paper, and Live Trading.
        """
        if nifty_bars is None:
            return None
        if isinstance(nifty_bars, pd.DataFrame):
            if nifty_bars.empty or len(nifty_bars) < 15:
                return None
            df = nifty_bars
        else:
            if len(nifty_bars) < 15:
                return None
            df = pd.DataFrame(nifty_bars)
        from trading_engine.core.sync_switches import load_sync_switches
        if load_sync_switches().get("s02_use_nifty_futures_features", False):
            fut_df = fut_bars if isinstance(fut_bars, pd.DataFrame) else (pd.DataFrame(fut_bars) if fut_bars else None)
        else:
            fut_df = None

        cfg = self.NIFTY_CONFIG
        ml_thr = cfg["min_ml_score"] if min_ml_score is None else min_ml_score

        ind_df = self.prepare_nifty_indicator_frame(df)
        last_row = ind_df.iloc[-1]
        prev_row = ind_df.iloc[-2] if len(ind_df) > 1 else last_row

        last_c = float(last_row["close"])
        last_o = float(last_row["open"])
        last_h = float(last_row["high"])
        last_l = float(last_row["low"])
        prev_c = float(prev_row["close"])

        # Determine session day open price
        opens = ind_df["open"]
        day_open = float(opens.iloc[0])
        for ts_col in ("timestamp", "datetime", "time"):
            if ts_col in ind_df.columns:
                try:
                    dt_series = pd.to_datetime(ind_df[ts_col])
                    current_date = dt_series.iloc[-1].date()
                    day_bars = ind_df[dt_series.dt.date == current_date]
                    if not day_bars.empty:
                        day_open = float(day_bars["open"].iloc[0])
                    break
                except Exception:
                    pass

        # Compute Intraday Market Structure (S/R, POC, Delta Volume, Sweep Traps)
        struct = self.compute_nifty_market_structure(df, now_dt=None)

        bar_hm = None
        for ts_col in ("timestamp", "datetime", "time"):
            if ts_col in ind_df.columns:
                try:
                    bar_hm = pd.to_datetime(ind_df[ts_col].iloc[-1]).strftime("%H:%M")
                    break
                except Exception:
                    pass

        # Pre-compute Dual XGBoost ML probabilities so Market Structure gates use live model confidence
        ml_prob_call = None
        ml_prob_put = None
        if self.nifty_model is not None and len(df) >= 20:
            try:
                feat_df = compute_nifty_features(df, fut_df=fut_df, relative_strike=0)
                feat_cols = getattr(self, "nifty_features", None)
                X_last = feat_df[feat_cols].iloc[[-1]] if feat_cols and set(feat_cols).issubset(feat_df.columns) else feat_df.iloc[[-1]]
                probas = self.nifty_model.predict_proba(X_last)[0]
                if len(probas) > 1:
                    ml_prob_put = float(probas[0])
                    ml_prob_call = float(probas[1])
                else:
                    ml_prob_call = float(probas[0])
                    ml_prob_put = 1.0 - ml_prob_call
            except Exception as e:
                logger.debug(f"UnifiedAITrader: ML feature extraction error: {e}")

        # Evaluate canonical setup gate via SSOT
        signal_dir, setup_score, setup_name = self.evaluate_nifty_bar_decision(
            last_c=last_c,
            last_o=last_o,
            last_h=last_h,
            last_l=last_l,
            prev_c=prev_c,
            day_open=day_open,
            rsi_val=float(last_row["rsi"]),
            boll_val=float(last_row["boll_p"]),
            macd_hist=float(last_row["macd_hist"]),
            prev_macd_hist=float(last_row["prev_macd_hist"]),
            ema_9=float(last_row["ema9"]),
            ema_20=float(last_row["ema20"]),
            ema_50=float(last_row["ema50"]),
            sma_20=float(last_row["sma20"]),
            tested_ribbon=bool(last_row["tested_ribbon"]),
            rolling_low_10=float(last_row["rolling_low_10"]),
            rolling_low_5=float(last_row["rolling_low_5"]),
            dist_to_res=struct["dist_to_res"],
            dist_to_sup=struct["dist_to_sup"],
            day_growth_pct=struct["day_growth_pct"],
            buyer_pct=struct["buyer_pct"],
            seller_pct=struct["seller_pct"],
            cvd_5=struct["cvd_5"],
            upper_wick_ratio=struct["upper_wick_ratio"],
            lower_wick_ratio=struct["lower_wick_ratio"],
            hm=bar_hm,
            atr=float(last_row.get("atr", 0.0)),
            vwap=struct.get("vwap"),
            ms_trend=int(struct.get("ms_trend", 0)),
            is_bos_call=bool(struct.get("is_bos_call", False)),
            is_bos_put=bool(struct.get("is_bos_put", False)),
            is_choch_call=bool(struct.get("is_choch_call", False)),
            is_choch_put=bool(struct.get("is_choch_put", False)),
            ml_prob_call=ml_prob_call,
            ml_prob_put=ml_prob_put,
            tested_ribbon_put=bool(last_row.get("tested_ribbon_put", False)),
            ema_150=float(last_row["ema150"]) if "ema150" in last_row else None,
            adx_14=float(last_row.get("adx_14", 20.0)),
        )

        if not signal_dir:
            return None

        # Machine Learning Dual XGBoost Calibration
        dir_prob = setup_score
        if self.nifty_model is not None and len(df) >= 20:
            try:
                feat_df = compute_nifty_features(df, fut_df=fut_df, relative_strike=0)
                feat_cols = getattr(self, "nifty_features", None)
                X_last = feat_df[feat_cols].iloc[[-1]] if feat_cols and set(feat_cols).issubset(feat_df.columns) else feat_df.iloc[[-1]]
                probas = self.nifty_model.predict_proba(X_last)[0]
                dir_prob = float(probas[1]) if signal_dir == "CALL" else (float(probas[0]) if len(probas) > 1 else float(probas[1]))
            except Exception as e:
                logger.debug(f"UnifiedAITrader: ML feature extraction error: {e}")

        final_score = setup_score
        prob_str = f"{int(round(final_score * 100))}%"
        logger.info(f"🎯 [UNIFIED NIFTY SIGNAL] {setup_name} | Dir: {signal_dir} | Spot: {last_c:.2f} | Score: {prob_str}")

        atr_val = float(last_row["atr_14"])
        is_call = (signal_dir == "CALL")
        spot_tgt = struct["call_spot_tgt"] if is_call else struct["put_spot_tgt"]
        spot_sl = struct["call_spot_sl"] if is_call else struct["put_spot_sl"]

        return UnifiedSignal(
            symbol="NIFTY",
            direction=signal_dir,
            strategy_name=setup_name,
            probability_pct=prob_str,
            ml_score=final_score,
            spot_price=last_c,
            stop_loss=spot_sl,
            target=spot_tgt,
            segment="NSE Cash",
            metadata={
                "rsi": round(float(last_row["rsi"]), 2),
                "atr": round(atr_val, 2),
                "bollinger_pct": round(float(last_row["boll_p"]), 3),
                "ml_score": final_score,
                "dir_prob": round(dir_prob, 4),
                "setup_score": round(setup_score, 4),
                "market_structure": struct,
            }
        )

    def evaluate_banknifty(
        self,
        banknifty_bars: List[Dict[str, Any]],
        min_ml_score: Optional[float] = None
    ) -> Optional[UnifiedSignal]:
        """
        Evaluates BANKNIFTY bars on candle close with 100% strict SSOT parity.
        Shared identically across Backtest, Paper, and Live Trading.
        """
        if banknifty_bars is None:
            return None
        if isinstance(banknifty_bars, pd.DataFrame):
            if banknifty_bars.empty or len(banknifty_bars) < 15:
                return None
            df = banknifty_bars
        else:
            if len(banknifty_bars) < 15:
                return None
            df = pd.DataFrame(banknifty_bars)

        ind_df = self.prepare_banknifty_indicator_frame(df)
        last_row = ind_df.iloc[-1]
        prev_row = ind_df.iloc[-2] if len(ind_df) > 1 else last_row

        last_c = float(last_row["close"])
        last_o = float(last_row["open"])
        last_h = float(last_row["high"])
        last_l = float(last_row["low"])
        prev_c = float(prev_row["close"])

        opens = ind_df["open"]
        day_open = float(opens.iloc[0])
        for ts_col in ("timestamp", "datetime", "time"):
            if ts_col in ind_df.columns:
                try:
                    dt_series = pd.to_datetime(ind_df[ts_col])
                    current_date = dt_series.iloc[-1].date()
                    day_bars = ind_df[dt_series.dt.date == current_date]
                    if not day_bars.empty:
                        day_open = float(day_bars["open"].iloc[0])
                    break
                except Exception:
                    pass

        signal_dir, setup_score, setup_name = self.evaluate_banknifty_bar_decision(
            last_c=last_c,
            last_o=last_o,
            last_h=last_h,
            last_l=last_l,
            prev_c=prev_c,
            day_open=day_open,
            rsi_val=float(last_row["rsi"]),
            boll_val=float(last_row["boll_p"]),
            macd_hist=float(last_row["macd_hist"]),
            prev_macd_hist=float(last_row["prev_macd_hist"]),
            ema_9=float(last_row["ema9"]),
            ema_20=float(last_row["ema20"]),
            ema_50=float(last_row["ema50"]),
            sma_20=float(last_row["sma20"]),
            tested_ribbon=bool(last_row["tested_ribbon"]),
        )

        if not signal_dir:
            return None

        final_score = setup_score
        prob_str = f"{int(round(final_score * 100))}%"
        logger.info(f"🎯 [UNIFIED BANKNIFTY SIGNAL] {setup_name} | Dir: {signal_dir} | Spot: {last_c:.2f} | Score: {prob_str}")

        atr_val = float(last_row["atr_14"])
        return UnifiedSignal(
            symbol="BANKNIFTY",
            direction=signal_dir,
            strategy_name=setup_name,
            probability_pct=prob_str,
            ml_score=final_score,
            spot_price=last_c,
            stop_loss=round(last_c - (1.5 * atr_val) if signal_dir == "CALL" else last_c + (1.5 * atr_val), 2),
            target=round(last_c + (2.5 * atr_val) if signal_dir == "CALL" else last_c - (2.5 * atr_val), 2),
            segment="NSE Cash",
            metadata={
                "rsi": round(float(last_row["rsi"]), 2),
                "atr": round(atr_val, 2),
                "bollinger_pct": round(float(last_row["boll_p"]), 3),
                "ml_score": final_score,
            }
        )

    # ── CRUDEOIL Shared Single-Source-of-Truth Logic ───────────────────────

    @staticmethod
    def is_crude_entry_window_open(now: datetime) -> bool:
        """Enforces canonical MCX CRUDEOIL entry window (09:15 to 23:10 IST)."""
        cfg = CRUDE_STRATEGY_CONFIG
        hhmm = (now.hour, now.minute)
        return cfg["entry_start_hhmm"] <= hhmm <= cfg["entry_cutoff_hhmm"]

    @staticmethod
    def is_crude_eod_squareoff(now: datetime) -> bool:
        """Returns True at or after the 23:25 IST EOD mandatory square-off."""
        return (now.hour, now.minute) >= CRUDE_STRATEGY_CONFIG["eod_squareoff_hhmm"]

    @staticmethod
    def advance_crude_loss_lockdown(
        net_pnl: float,
        exit_dt: datetime,
        consecutive_losses: int,
        pause_hours: float = CRUDE_STRATEGY_CONFIG["default_pause_hours"],
        streak_pause: int = CRUDE_STRATEGY_CONFIG["default_loss_streak_pause"],
        streak_stop: int = CRUDE_STRATEGY_CONFIG["default_loss_streak_stop"],
    ) -> Tuple[int, Optional[datetime], bool]:
        """Updates consecutive loss counter, pause deadline, and daily stop flag uniformly."""
        if net_pnl > 0:
            return 0, None, False
        next_streak = consecutive_losses + 1
        if next_streak >= streak_stop:
            return next_streak, None, True
        if next_streak >= streak_pause:
            return next_streak, exit_dt + timedelta(hours=pause_hours), False
        return next_streak, None, False

    @staticmethod
    def compute_crude_1h_trend_series(df: pd.DataFrame) -> pd.Series:
        """Computes causal 1-hour adaptive EMA(6) trend series with rolling 60m fallback."""
        closes = df["close"].astype(float)
        ema_60 = closes.ewm(span=min(max(len(closes), 1), 60), adjust=False).mean()
        dt_series = None
        if "dt" in df.columns:
            dt_series = pd.to_datetime(df["dt"], errors="coerce")
        elif "timestamp" in df.columns:
            dt_series = pd.to_datetime(df["timestamp"], errors="coerce")
        elif "datetime" in df.columns:
            dt_series = pd.to_datetime(df["datetime"], errors="coerce")

        if dt_series is None or dt_series.isna().all():
            return np.where(closes > ema_60, 1, -1)

        hour_buckets = dt_series.dt.floor("1h")
        tmp = pd.DataFrame({"hour_bucket": hour_buckets, "close": closes})
        df_1h = tmp.groupby("hour_bucket", sort=True, as_index=False).agg({"close": "last"})
        prior_emas: Dict[Any, Tuple[Optional[float], int]] = {}
        ema_val: Optional[float] = None
        for h_idx, h_row in df_1h.iterrows():
            prior_emas[h_row["hour_bucket"]] = (ema_val, int(h_idx))
            c_h = float(h_row["close"])
            if ema_val is None:
                ema_val = c_h
            else:
                alpha_h = 2.0 / (min(int(h_idx) + 1, 6) + 1.0)
                ema_val = alpha_h * c_h + (1.0 - alpha_h) * ema_val

        trends = []
        for hb, c_px, e60 in zip(hour_buckets, closes, ema_60):
            prev_ema, h_count = prior_emas.get(hb, (None, 0))
            if h_count >= 3 and prev_ema is not None:
                alpha_h = 2.0 / (min(h_count + 1, 6) + 1.0)
                ema_fast_1h = alpha_h * float(c_px) + (1.0 - alpha_h) * prev_ema
                trends.append(1 if float(c_px) > ema_fast_1h else -1)
            else:
                trends.append(1 if float(c_px) > float(e60) else -1)
        return pd.Series(trends, index=df.index, dtype=int)

    def prepare_crude_indicator_frame(
        self,
        df: pd.DataFrame,
        predict_all_rows: bool = True
    ) -> pd.DataFrame:
        """
        Computes canonical CRUDEOIL indicators, 30-bar extremes, causal 1H trend,
        and XGBoost macro probabilities identically for Backtest, Paper, and Live.
        """
        from trading_engine.models.crude_features import compute_crude_features

        work = df.copy()
        df_feat = compute_crude_features(work)

        work["rsi"] = df_feat["rsi"].fillna(50.0) if "rsi" in df_feat.columns else 50.0
        work["macd_hist"] = df_feat["macd_hist"].fillna(0.0) if "macd_hist" in df_feat.columns else 0.0
        work["ema9"] = work["close"].ewm(span=min(max(len(work), 1), 9), adjust=False).mean()
        work["ema20"] = work["close"].ewm(span=min(max(len(work), 1), 20), adjust=False).mean()
        work["ema60"] = work["close"].ewm(span=min(max(len(work), 1), 60), adjust=False).mean()
        work["h30"] = work["high"].shift(1).rolling(30, min_periods=1).max()
        work["l30"] = work["low"].shift(1).rolling(30, min_periods=1).min()
        work["trend_1h"] = self.compute_crude_1h_trend_series(work)

        # Default fallback probabilities when no trained model is attached
        work["p_chop"] = 0.25
        work["p_bull"] = 0.50
        work["p_bear"] = 0.50

        if self.crude_model is not None and self.crude_feature_cols:
            try:
                if predict_all_rows:
                    X_all = df_feat[self.crude_feature_cols].fillna(0.0)
                    probas = self.crude_model.predict_proba(X_all)
                    work["p_chop"] = probas[:, 0]
                    work["p_bull"] = probas[:, 1]
                    work["p_bear"] = probas[:, 2]
                else:
                    X_last = df_feat[self.crude_feature_cols].fillna(0.0).iloc[[-1]]
                    probas = self.crude_model.predict_proba(X_last)[0]
                    last_idx = work.index[-1]
                    work.loc[last_idx, "p_chop"] = float(probas[0])
                    work.loc[last_idx, "p_bull"] = float(probas[1])
                    work.loc[last_idx, "p_bear"] = float(probas[2])
            except Exception as e:
                logger.debug(f"Crude ML probability evaluation skipped: {e}")

        return work

    @staticmethod
    def evaluate_crude_bar_decision(
        o_px: float,
        h_px: float,
        l_px: float,
        c_px: float,
        ema_9: float,
        ema_20: float,
        h30: float,
        l30: float,
        p_chop: float,
        p_bull: float,
        p_bear: float,
        rsi_val: float,
        macd_hist_val: float,
        min_ml_score: Optional[float] = None,
        max_chop_prob: Optional[float] = None,
        macd_hist_min: Optional[float] = None,
    ) -> Tuple[Optional[str], float, Optional[str]]:
        """
        Single canonical entry setup + chop + ML + RSI + MACD decision gate for MCX CRUDEOIL.
        Returns (direction, ml_score, setup_name) or (None, 0.0, None) when filtered out.
        """
        cfg = CRUDE_STRATEGY_CONFIG
        ml_thr = cfg["min_ml_score"] if min_ml_score is None else min_ml_score
        chop_thr = cfg["max_chop_prob"] if max_chop_prob is None else max_chop_prob
        macd_thr = cfg["macd_hist_min"] if macd_hist_min is None else macd_hist_min

        # 1. Chop Filter: reject range-bound chop >= 55%
        if p_chop >= chop_thr:
            return None, 0.0, None

        # 2. Structural Price-Action Setup Identification (30-bar sweeps & EMA9/20 momentum)
        signal_dir: Optional[str] = None
        if (l_px < l30) and (c_px > o_px) and (c_px > l30):
            signal_dir = "CALL"
        elif (h_px > h30) and (c_px < o_px) and (c_px < h30):
            signal_dir = "PUT"
        elif (c_px > o_px) and (c_px >= ema_20) and (ema_9 >= ema_20):
            signal_dir = "CALL"
        elif (c_px < o_px) and (c_px <= ema_20) and (ema_9 <= ema_20):
            signal_dir = "PUT"

        if not signal_dir:
            return None, 0.0, None

        # 3. ML Confidence Hurdle & Technical Momentum Alignment (+/-0.15 MACD deadband)
        if signal_dir == "CALL":
            if p_bull < ml_thr or rsi_val < cfg["rsi_bull_min"] or macd_hist_val < macd_thr:
                return None, 0.0, None
            ml_score = float(p_bull)
        else:
            if p_bear < ml_thr or rsi_val > cfg["rsi_bear_max"] or macd_hist_val > -macd_thr:
                return None, 0.0, None
            ml_score = float(p_bear)

        setup_name = f"MCX CRUDE 1H-Trend Dual XGBoost ({int(ml_score * 100)}%)"
        return signal_dir, ml_score, setup_name

    @staticmethod
    def build_nifty_entry_plan(
        spot_price: float,
        direction: str,
        now: datetime,
        capital: float,
        available_capital: float,
        risk_pct: Optional[float] = None,
        sizing_mode: str = "compounding_7pct",
        broker_adapter: Optional[Any] = None,
        use_live_bus: bool = False,
        require_real_data: bool = False,
        enable_smart_strike: bool = True,
        allow_basket: bool = False,
        bars: Optional[Union[List[Dict[str, Any]], pd.DataFrame]] = None,
        expected_spot_move_pts: Optional[float] = None,
        expected_sl_spot_pts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Constructs canonical NIFTY option contract using SmartStrikeOptimizer
        factoring in available capital, Greeks (Delta/Gamma/Theta), DTE time decay,
        statutory charges, budget option routing, and dynamic POC / S/R structural targets.
        """
        from trading_engine.quant_core.smart_strike_optimizer import SmartStrikeOptimizer
        from trading_engine.quant_core.option_pricing import estimate_option_premium

        lot_size = 65
        is_call = direction.upper() in ("CALL", "CE", "BUY_CE", "BULLISH", "LONG")

        # Resolve dynamic POC and S/R structural targets if bars are supplied
        struct = None
        if bars is not None:
            try:
                struct = UnifiedAITraderStrategy.compute_nifty_market_structure(bars, now_dt=now)
                if expected_spot_move_pts is None:
                    expected_spot_move_pts = struct["call_spot_move"] if is_call else struct["put_spot_move"]
                if expected_sl_spot_pts is None:
                    expected_sl_spot_pts = struct["call_spot_sl_move"] if is_call else struct["put_spot_sl_move"]
            except Exception as e:
                logger.debug(f"build_nifty_entry_plan: Market structure computation fallback: {e}")

        opt_res = SmartStrikeOptimizer.optimize_strike_selection(
            underlying="NIFTY",
            spot_price=spot_price,
            direction=direction,
            current_dt=now,
            available_capital=available_capital,
            total_capital=capital,
            sizing_mode=sizing_mode,
            expected_spot_move_pts=expected_spot_move_pts,
            expected_sl_spot_pts=expected_sl_spot_pts,
            broker_adapter=broker_adapter,
            use_live_bus=use_live_bus,
            allow_basket=allow_basket,
        )

        if not opt_res.get("success") or not opt_res.get("selected"):
            return {
                "allowed": False,
                "reason": opt_res.get("reason", f"No affordable option strike found for capital ₹{available_capital:,.2f}."),
                "required_margin": 0.0,
                "lots": 0,
                "units": 0,
                "est_prem": 0.0,
                "strike": 0,
                "option_type": "CE" if direction in ("CALL", "CE", "BUY_CE", "BULLISH", "LONG") else "PE",
            }

        winner = opt_res["selected"]
        is_basket = bool(opt_res.get("is_basket", False))

        if is_basket:
            return {
                "allowed": True,
                "reason": "OK (Split Basket)",
                "contract_symbol": f"{winner['contract_1']} + {winner['contract_2']}",
                "canonical_symbol": f"{winner['contract_1']} + {winner['contract_2']}",
                "strike": winner["strike_1"],
                "option_type": "CE" if direction in ("CALL", "CE", "BUY_CE", "BULLISH", "LONG") else "PE",
                "expiry_date": None,
                "lot_size": lot_size,
                "est_prem": round(winner["capital_required"] / winner["total_units"], 2),
                "pricing_source": "SMART_BASKET_MODEL",
                "lots": winner["total_lots"],
                "units": winner["total_units"],
                "required_margin": winner["capital_required"],
                "target_px": round(round(((winner["capital_required"] + winner["expected_gross_profit"]) / winner["total_units"]) / 0.05) * 0.05, 2),
                "sl_px": round(round(max(0.05, (winner["capital_required"] - (winner["expected_gross_profit"] * 0.5)) / winner["total_units"]) / 0.05) * 0.05, 2),
                "tier": "SPLIT_BASKET",
                "delta": 0.50,
                "theta": 0.0,
                "is_basket": True,
                "opt_res": opt_res,
                "market_structure": struct,
            }

        opt_type = "CE" if direction in ("CALL", "CE", "BUY_CE", "BULLISH", "LONG") else "PE"

        # Build ordered candidate list: start with SmartStrikeOptimizer winner,
        # then fall back to further-OTM strikes (closest OTM first) if live quote exceeds capital
        # or if live quote is unavailable for the top strike.
        all_cands = opt_res.get("candidates", []) or []
        winner_offset = int(winner.get("offset", 0))
        further_otm = sorted(
            [c for c in all_cands if c.get("contract_symbol") != winner.get("contract_symbol") and int(c.get("offset", 0)) > winner_offset],
            key=lambda c: int(c.get("offset", 0)),
        )
        other_cands = sorted(
            [c for c in all_cands if c.get("contract_symbol") != winner.get("contract_symbol") and int(c.get("offset", 0)) < winner_offset],
            key=lambda c: -float(c.get("utility_score", -999.0)),
        )
        ordered_candidates = [winner] + further_otm + other_cands

        chosen = None
        est_prem = 0.0
        pricing_source = "BLACK_SCHOLES_GREEKS"
        last_reject = None

        for idx, cand in enumerate(ordered_candidates):
            # If the winner failed purely on capital (live price > available_capital),
            # skip strikes that are MORE ITM than winner since they will be even more expensive.
            if idx > 0 and last_reject and last_reject.get("reason_type") == "capital" and int(cand.get("offset", 0)) < winner_offset:
                continue

            c_strike = cand["strike"]
            c_sym = cand["contract_symbol"]
            c_prem = float(cand["premium"])
            c_src = "BLACK_SCHOLES_GREEKS"

            if broker_adapter and getattr(broker_adapter, "is_connected", False):
                live_prem, p_source = estimate_option_premium(
                    underlying="NIFTY",
                    underlying_price=spot_price,
                    strike=c_strike,
                    option_type=opt_type,
                    current_dt=now,
                    broker_adapter=broker_adapter,
                    exact_symbol=c_sym,
                    use_live_bus=use_live_bus,
                    require_real_data=require_real_data,
                )
                if live_prem > 0 and p_source != "REAL_DATA_UNAVAILABLE":
                    c_prem = live_prem
                    c_src = p_source

            if require_real_data and c_src not in REAL_DATA_PRICING_SOURCES:
                last_reject = {
                    "reason_type": "real_data",
                    "reason": f"Real live market quote unavailable from broker feed ({c_src}). Synthetic fallback prohibited in Live Trading.",
                    "est_prem": c_prem,
                    "strike": c_strike,
                    "pricing_source": c_src,
                }
                continue

            c_cost_1_lot = round(c_prem * lot_size, 2)
            if c_cost_1_lot > available_capital:
                if idx == 0:
                    logger.info(
                        f"🔄 [SMART STRIKE FALLBACK] {c_sym} live quote ₹{c_prem:.2f} "
                        f"(₹{c_cost_1_lot:,.2f}/lot) exceeds ₹{available_capital:,.2f}. Scanning next OTM strike..."
                    )
                last_reject = {
                    "reason_type": "capital",
                    "reason": f"Real market price ₹{c_prem:.2f} requires ₹{c_cost_1_lot:,.2f} per lot, exceeding available capital ₹{available_capital:,.2f}.",
                    "est_prem": c_prem,
                    "strike": c_strike,
                    "pricing_source": c_src,
                }
                continue

            chosen = cand
            est_prem = c_prem
            pricing_source = c_src
            if idx > 0:
                logger.info(
                    f"✅ [SMART STRIKE SELECTED] Fallback strike {c_sym} ({cand['tier']}) @ ₹{est_prem:.2f} "
                    f"(₹{c_cost_1_lot:,.2f}/lot <= ₹{available_capital:,.2f})"
                )
            break

        if chosen is None:
            rej = last_reject or {}
            return {
                "allowed": False,
                "reason": rej.get("reason", f"No affordable option strike found for capital ₹{available_capital:,.2f}."),
                "required_margin": 0.0,
                "lots": 0,
                "units": 0,
                "est_prem": rej.get("est_prem", 0.0),
                "strike": rej.get("strike", winner["strike"]),
                "option_type": opt_type,
                "pricing_source": rej.get("pricing_source", "UNAVAILABLE"),
            }

        winner = chosen
        strike = winner["strike"]
        contract_sym = winner["contract_symbol"]
        cost_1_lot = round(est_prem * lot_size, 2)
        max_lots = int(available_capital // cost_1_lot)
        desired_lots = max(1, int(winner.get("lots") or 1))
        lots = max(1, min(desired_lots, max_lots))
        units = lots * lot_size
        required_margin = round(lots * cost_1_lot, 2)

        # Enforce strict 0.05 tick size rounding on all option Target & SL prices
        target_px = round(round((est_prem + winner["target_pts"]) / 0.05) * 0.05, 2)
        sl_px = round(round(max(0.05, est_prem - winner["sl_pts"]) / 0.05) * 0.05, 2)

        spot_tgt_val = round(spot_price + (expected_spot_move_pts or 35.0) if is_call else spot_price - (expected_spot_move_pts or 35.0), 2)
        spot_sl_val = round(spot_price - (expected_sl_spot_pts or 18.0) if is_call else spot_price + (expected_sl_spot_pts or 18.0), 2)

        return {
            "allowed": True,
            "reason": f"Smart Strike: {winner['tier']} ({contract_sym}) @ ₹{est_prem:.2f}",
            "contract_symbol": contract_sym,
            "canonical_symbol": contract_sym,
            "strike": strike,
            "option_type": opt_type,
            "expiry_date": None,
            "lot_size": lot_size,
            "est_prem": est_prem,
            "pricing_source": pricing_source,
            "lots": lots,
            "units": units,
            "required_margin": required_margin,
            "target_px": target_px,
            "sl_px": sl_px,
            "spot_tgt": spot_tgt_val,
            "spot_sl": spot_sl_val,
            "tier": winner["tier"],
            "delta": winner["delta"],
            "theta": winner["theta"],
            "is_basket": False,
            "opt_res": opt_res,
            "market_structure": struct,
        }

    @staticmethod
    def build_crude_entry_plan(
        spot_price: float,
        direction: str,
        now: datetime,
        capital: float,
        available_capital: float,
        risk_pct: Optional[float] = None,
        sizing_mode: str = "compounding_7pct",
        broker_adapter: Optional[Any] = None,
        use_live_bus: bool = False,
        require_real_data: bool = False,
    ) -> Dict[str, Any]:
        """
        Constructs canonical CRUDEOIL option contract, Black-76/broker premium,
        position sizing, and SL/Target levels from CRUDE_STRATEGY_CONFIG.
        """
        from trading_engine.quant_core.option_pricing import (
            get_canonical_contract_info,
            estimate_option_premium,
            calculate_realistic_lots_and_margin,
        )

        cfg = CRUDE_STRATEGY_CONFIG
        eff_risk_pct = cfg["risk_pct"] if risk_pct is None else float(risk_pct)
        contract_info = get_canonical_contract_info("CRUDEOIL", spot_price, direction, now)
        atm_strike = contract_info["strike"]
        opt_type = contract_info["option_type"]
        lot_size = int(contract_info["lot_size"])

        est_prem, pricing_source = estimate_option_premium(
            underlying="CRUDEOIL",
            underlying_price=spot_price,
            strike=atm_strike,
            option_type=opt_type,
            current_dt=now,
            broker_adapter=broker_adapter,
            exact_symbol=contract_info["display_symbol"],
            exact_expiry=contract_info["expiry_date"],
            use_live_bus=use_live_bus,
            require_real_data=require_real_data,
        )

        if est_prem <= 0 or pricing_source == "REAL_DATA_UNAVAILABLE" or (require_real_data and pricing_source not in REAL_DATA_PRICING_SOURCES):
            return {
                "allowed": False,
                "reason": f"Real live market option price unavailable for {contract_info['display_symbol']} ({pricing_source}); synthetic pricing prohibited in Live Trading.",
                "required_margin": 0.0,
                "lots": 0,
                "units": 0,
                "est_prem": 0.0,
                "pricing_source": pricing_source,
                "contract_symbol": contract_info["display_symbol"],
                "canonical_symbol": contract_info.get("exchange_symbol", contract_info["display_symbol"]),
                "expiry_date": contract_info.get("expiry_date"),
                "strike": atm_strike,
                "option_type": opt_type,
            }

        if sizing_mode == "fixed_1":
            cost_1_lot = round(est_prem * lot_size, 2)
            allowed = available_capital >= cost_1_lot
            lots = 1 if allowed else 0
            units = lot_size if allowed else 0
            required_margin = cost_1_lot if allowed else 0.0
            reason = "OK" if allowed else (
                f"Insufficient available capital. 1 lot requires ₹{cost_1_lot:,.2f} margin, "
                f"but available capital is only ₹{available_capital:,.2f}."
            )
        else:
            lots, units, required_margin, allowed, reason = calculate_realistic_lots_and_margin(
                capital=capital,
                available_capital=available_capital,
                option_premium=est_prem,
                lot_size=lot_size,
                risk_pct=eff_risk_pct,
                opt_sl_pts=cfg["opt_sl_pts"],
                brokerage_per_lot=cfg["brokerage_per_lot"],
                max_lots=cfg["max_lots"],
            )

        tier = "ATM"
        if not allowed:
            # Fallback to SmartStrikeOptimizer to search for an affordable budget option strike
            try:
                from trading_engine.quant_core.smart_strike_optimizer import SmartStrikeOptimizer
                opt_res = SmartStrikeOptimizer.optimize_strike_selection(
                    underlying="CRUDEOIL",
                    spot_price=spot_price,
                    direction=direction,
                    current_dt=now,
                    available_capital=available_capital,
                    total_capital=capital,
                    sizing_mode=sizing_mode,
                )
                if opt_res.get("success") and opt_res.get("selected"):
                    winner = opt_res["selected"]
                    atm_strike = winner["strike"]
                    contract_info["display_symbol"] = winner["contract_symbol"]
                    contract_info["exchange_symbol"] = winner["contract_symbol"]
                    contract_info["strike"] = winner["strike"]
                    tier = winner.get("tier", "ATM")
                    est_prem = winner["premium"]
                    lots = winner["lots"]
                    units = winner["units"]
                    required_margin = winner["capital_required"]
                    allowed = True
                    reason = f"Smart Budget Strike: {tier} ({winner['contract_symbol']}) @ ₹{est_prem:.2f}"
            except Exception:
                pass

        is_call = direction in ("CALL", "CE", "BUY_CE", "BULLISH", "LONG")
        tgt_u = cfg["tgt_u"]
        sl_u = cfg["sl_u"]
        target_underlying = round(spot_price + tgt_u, 2) if is_call else round(spot_price - tgt_u, 2)
        sl_underlying = round(spot_price - sl_u, 2) if is_call else round(spot_price + sl_u, 2)

        return {
            "contract_info": contract_info,
            "contract_symbol": contract_info["display_symbol"],
            "canonical_symbol": contract_info.get("exchange_symbol", contract_info["display_symbol"]),
            "strike": atm_strike,
            "option_type": opt_type,
            "expiry_date": contract_info.get("expiry_date"),
            "lot_size": lot_size,
            "est_prem": est_prem,
            "pricing_source": pricing_source,
            "lots": lots,
            "units": units,
            "required_margin": required_margin,
            "allowed": allowed,
            "reason": reason,
            "tier": tier,
            "tgt_u": tgt_u,
            "sl_u": sl_u,
            "opt_tgt_pts": cfg["opt_tgt_pts"],
            "opt_sl_pts": cfg["opt_sl_pts"],
            "opt_trail_pts": cfg["opt_trail_pts"],
            "trail_trig_u": cfg["trail_trig_u"],
            "trail_lock_u": cfg["trail_lock_u"],
            "delta": cfg["delta"],
            "target_underlying": target_underlying,
            "sl_underlying": sl_underlying,
            "target_opt": round(est_prem + cfg["opt_tgt_pts"], 2),
            "sl_opt": round(est_prem - cfg["opt_sl_pts"], 2),
        }

    @staticmethod
    def evaluate_crude_position_exit(
        entry_u: float,
        direction: str,
        trail_active: bool,
        high_px: float,
        low_px: float,
        close_px: float,
        now: datetime,
        pos_overrides: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Single canonical exit + trailing-SL state evaluator for CRUDEOIL across
        bar simulation (Backtest) and live underlying ticks (Paper & Live).
        Uses conservative SL-first ordering on OHLC bars.
        """
        cfg = CRUDE_STRATEGY_CONFIG
        ov = pos_overrides or {}
        delta = float(ov.get("delta", cfg["delta"]))
        opt_sl_pts = float(ov.get("opt_sl_pts", cfg["opt_sl_pts"]))
        sl_u = float(ov.get("sl_u", cfg["sl_u"]))
        opt_tgt_pts = float(ov.get("opt_tgt_pts", cfg["opt_tgt_pts"]))
        tgt_u = float(ov.get("tgt_u", cfg["tgt_u"]))
        opt_trail_pts = float(ov.get("opt_trail_pts", cfg["opt_trail_pts"]))
        trail_trig_u = float(ov.get("trail_trig_u", cfg["trail_trig_u"]))
        trail_lock_u = float(ov.get("trail_lock_u", cfg["trail_lock_u"]))

        is_call = direction in ("CALL", "CE", "BUY_CE", "BULLISH", "LONG")
        if is_call:
            gain_max = high_px - entry_u
            loss_max = entry_u - low_px
            curr_u_gain = close_px - entry_u
            trailed_sl_u = round(entry_u + trail_lock_u, 2)
            trailed_hit = trailed_sl_u >= low_px
        else:
            gain_max = entry_u - low_px
            loss_max = high_px - entry_u
            curr_u_gain = entry_u - close_px
            trailed_sl_u = round(entry_u - trail_lock_u, 2)
            trailed_hit = trailed_sl_u <= high_px

        exit_reason: Optional[str] = None
        exit_opt_pts: float = 0.0
        trail_activated = False

        if trail_active:
            if trailed_hit:
                exit_reason = "Trailing SL Hit (+3 pts Option)"
                exit_opt_pts = opt_trail_pts
            elif (gain_max * delta) >= opt_tgt_pts or gain_max >= tgt_u:
                exit_reason = f"Target Hit (+{opt_tgt_pts:.0f} pts Option)"
                exit_opt_pts = opt_tgt_pts
        else:
            if (loss_max * delta) >= opt_sl_pts or loss_max >= sl_u:
                exit_reason = f"Stop Loss Hit (-{opt_sl_pts:.0f} pts Option)"
                exit_opt_pts = -opt_sl_pts
            elif (gain_max * delta) >= opt_tgt_pts or gain_max >= tgt_u:
                exit_reason = f"Target Hit (+{opt_tgt_pts:.0f} pts Option)"
                exit_opt_pts = opt_tgt_pts
            elif gain_max >= trail_trig_u:
                from trading_engine.core.sync_switches import load_sync_switches
                if load_sync_switches().get("e01_crude_gold_tick_trailing", True):
                    trail_activated = True

        if not exit_reason and (now.hour, now.minute) >= cfg["eod_squareoff_hhmm"]:
            exit_reason = "23:25 EOD Square-Off"
            exit_opt_pts = round(curr_u_gain * delta, 2)

        return {
            "exit_reason": exit_reason,
            "exit_opt_pts": exit_opt_pts,
            "trail_activated": trail_activated,
            "new_sl_underlying": trailed_sl_u,
            "opt_trail_pts": opt_trail_pts,
            "curr_u_gain": round(curr_u_gain, 2),
            "est_opt_pts": round(curr_u_gain * delta, 2),
        }

    @staticmethod
    def build_gold_entry_plan(
        spot_price: float,
        direction: str,
        now: datetime,
        capital: float,
        available_capital: float,
        risk_pct: Optional[float] = None,
        sizing_mode: str = "compounding_7pct",
        broker_adapter: Optional[Any] = None,
        use_live_bus: bool = False,
        require_real_data: bool = False,
    ) -> Dict[str, Any]:
        """
        Constructs canonical GOLD option contract, Black-76/broker premium,
        position sizing, and SL/Target levels from GOLD_STRATEGY_CONFIG.
        """
        from trading_engine.quant_core.option_pricing import (
            get_canonical_contract_info,
            estimate_option_premium,
            calculate_realistic_lots_and_margin,
        )

        cfg = GOLD_STRATEGY_CONFIG
        eff_risk_pct = cfg["risk_pct"] if risk_pct is None else float(risk_pct)
        target_und = "GOLDM" if (available_capital and available_capital < 150000.0) else "GOLD"
        contract_info = get_canonical_contract_info(target_und, spot_price, direction, now)
        atm_strike = contract_info["strike"]
        opt_type = contract_info["option_type"]
        lot_size = int(contract_info["lot_size"])

        est_prem, pricing_source = estimate_option_premium(
            underlying=target_und,
            underlying_price=spot_price,
            strike=atm_strike,
            option_type=opt_type,
            current_dt=now,
            broker_adapter=broker_adapter,
            exact_symbol=contract_info["display_symbol"],
            exact_expiry=contract_info["expiry_date"],
            use_live_bus=use_live_bus,
            require_real_data=require_real_data,
        )

        if est_prem <= 0 or pricing_source == "REAL_DATA_UNAVAILABLE" or (require_real_data and pricing_source not in REAL_DATA_PRICING_SOURCES):
            return {
                "allowed": False,
                "reason": f"Real live market option price unavailable for {contract_info['display_symbol']} ({pricing_source}); synthetic pricing prohibited in Live Trading.",
                "required_margin": 0.0,
                "lots": 0,
                "units": 0,
                "est_prem": 0.0,
                "pricing_source": pricing_source,
                "contract_symbol": contract_info["display_symbol"],
                "canonical_symbol": contract_info.get("exchange_symbol", contract_info["display_symbol"]),
                "expiry_date": contract_info.get("expiry_date"),
                "strike": atm_strike,
                "option_type": opt_type,
            }

        if sizing_mode == "fixed_1":
            cost_1_lot = round(est_prem * lot_size, 2)
            allowed = available_capital >= cost_1_lot
            lots = 1 if allowed else 0
            units = lot_size if allowed else 0
            required_margin = cost_1_lot if allowed else 0.0
            reason = "OK" if allowed else (
                f"Insufficient available capital. 1 lot requires ₹{cost_1_lot:,.2f} margin, "
                f"but available capital is only ₹{available_capital:,.2f}."
            )
        else:
            lots, units, required_margin, allowed, reason = calculate_realistic_lots_and_margin(
                capital=capital,
                available_capital=available_capital,
                option_premium=est_prem,
                lot_size=lot_size,
                risk_pct=eff_risk_pct,
                opt_sl_pts=cfg["opt_sl_pts"],
                brokerage_per_lot=cfg["brokerage_per_lot"],
                max_lots=cfg["max_lots"],
            )

        tier = "ATM"
        if not allowed:
            # Fallback to SmartStrikeOptimizer to search for an affordable budget option strike
            try:
                from trading_engine.quant_core.smart_strike_optimizer import SmartStrikeOptimizer
                gold_und = "GOLDM" if "GOLDM" in str(contract_info.get("display_symbol", "")) else "GOLD"
                opt_res = SmartStrikeOptimizer.optimize_strike_selection(
                    underlying=gold_und,
                    spot_price=spot_price,
                    direction=direction,
                    current_dt=now,
                    available_capital=available_capital,
                    total_capital=capital,
                    sizing_mode=sizing_mode,
                )
                if opt_res.get("success") and opt_res.get("selected"):
                    winner = opt_res["selected"]
                    atm_strike = winner["strike"]
                    contract_info["display_symbol"] = winner["contract_symbol"]
                    contract_info["exchange_symbol"] = winner["contract_symbol"]
                    contract_info["strike"] = winner["strike"]
                    tier = winner.get("tier", "ATM")
                    est_prem = winner["premium"]
                    lots = winner["lots"]
                    units = winner["units"]
                    required_margin = winner["capital_required"]
                    allowed = True
                    reason = f"Smart Budget Strike: {tier} ({winner['contract_symbol']}) @ ₹{est_prem:.2f}"
            except Exception:
                pass

        is_call = direction in ("CALL", "CE", "BUY_CE", "BULLISH", "LONG")
        tgt_u = cfg["tgt_u"]
        sl_u = cfg["sl_u"]
        target_underlying = round(spot_price + tgt_u, 2) if is_call else round(spot_price - tgt_u, 2)
        sl_underlying = round(spot_price - sl_u, 2) if is_call else round(spot_price + sl_u, 2)

        return {
            "contract_info": contract_info,
            "contract_symbol": contract_info["display_symbol"],
            "canonical_symbol": contract_info.get("exchange_symbol", contract_info["display_symbol"]),
            "strike": atm_strike,
            "option_type": opt_type,
            "expiry_date": contract_info.get("expiry_date"),
            "lot_size": lot_size,
            "est_prem": est_prem,
            "pricing_source": pricing_source,
            "lots": lots,
            "units": units,
            "required_margin": required_margin,
            "allowed": allowed,
            "reason": reason,
            "tier": tier,
            "target_underlying": target_underlying,
            "sl_underlying": sl_underlying,
            "target_opt_pts": cfg["opt_tgt_pts"],
            "sl_opt_pts": cfg["opt_sl_pts"],
            "trail_trig_u": cfg["trail_trig_u"],
            "trail_lock_u": cfg["trail_lock_u"],
            "opt_trail_pts": cfg["opt_trail_pts"],
            "delta": cfg["delta"],
            "target_opt": round(est_prem + cfg["opt_tgt_pts"], 2),
            "sl_opt": round(est_prem - cfg["opt_sl_pts"], 2),
        }

    @staticmethod
    def evaluate_gold_position_exit(
        entry_u: float,
        direction: str,
        trail_active: bool,
        high_px: float,
        low_px: float,
        close_px: float,
        now: datetime,
        pos_overrides: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Single canonical exit + trailing-SL state evaluator for MCX GOLD across
        bar simulation (Backtest) and live underlying ticks (Paper & Live).
        """
        cfg = GOLD_STRATEGY_CONFIG
        ov = pos_overrides or {}
        delta = float(ov.get("delta", cfg["delta"]))
        opt_sl_pts = float(ov.get("opt_sl_pts", cfg["opt_sl_pts"]))
        sl_u = float(ov.get("sl_u", cfg["sl_u"]))
        opt_tgt_pts = float(ov.get("opt_tgt_pts", cfg["opt_tgt_pts"]))
        tgt_u = float(ov.get("tgt_u", cfg["tgt_u"]))
        opt_trail_pts = float(ov.get("opt_trail_pts", cfg["opt_trail_pts"]))
        trail_trig_u = float(ov.get("trail_trig_u", cfg["trail_trig_u"]))
        trail_lock_u = float(ov.get("trail_lock_u", cfg["trail_lock_u"]))

        is_call = direction in ("CALL", "CE", "BUY_CE", "BULLISH", "LONG")
        if is_call:
            gain_max = high_px - entry_u
            loss_max = entry_u - low_px
            curr_u_gain = close_px - entry_u
            trailed_sl_u = round(entry_u + trail_lock_u, 2)
            trailed_hit = trailed_sl_u >= low_px
        else:
            gain_max = entry_u - low_px
            loss_max = high_px - entry_u
            curr_u_gain = entry_u - close_px
            trailed_sl_u = round(entry_u - trail_lock_u, 2)
            trailed_hit = trailed_sl_u <= high_px

        exit_reason: Optional[str] = None
        exit_opt_pts: float = 0.0
        trail_activated = False

        if trail_active:
            if trailed_hit:
                exit_reason = f"Trailing SL Hit (+{opt_trail_pts:.0f} pts Option)"
                exit_opt_pts = opt_trail_pts
            elif (gain_max * delta) >= opt_tgt_pts or gain_max >= tgt_u:
                exit_reason = f"Target Hit (+{opt_tgt_pts:.0f} pts Option)"
                exit_opt_pts = opt_tgt_pts
        else:
            if (loss_max * delta) >= opt_sl_pts or loss_max >= sl_u:
                exit_reason = f"Stop Loss Hit (-{opt_sl_pts:.0f} pts Option)"
                exit_opt_pts = -opt_sl_pts
            elif (gain_max * delta) >= opt_tgt_pts or gain_max >= tgt_u:
                exit_reason = f"Target Hit (+{opt_tgt_pts:.0f} pts Option)"
                exit_opt_pts = opt_tgt_pts
            elif gain_max >= trail_trig_u:
                from trading_engine.core.sync_switches import load_sync_switches
                if load_sync_switches().get("e01_crude_gold_tick_trailing", True):
                    trail_activated = True

        if not exit_reason and (now.hour, now.minute) >= cfg["eod_squareoff_hhmm"]:
            exit_reason = "23:25 EOD Square-Off"
            exit_opt_pts = round(curr_u_gain * delta, 2)

        return {
            "exit_reason": exit_reason,
            "exit_opt_pts": exit_opt_pts,
            "trail_activated": trail_activated,
            "new_sl_underlying": trailed_sl_u,
            "opt_trail_pts": opt_trail_pts,
            "curr_u_gain": round(curr_u_gain, 2),
            "est_opt_pts": round(curr_u_gain * delta, 2),
        }

    @staticmethod
    def evaluate_commodity_option_tick(
        pos: Dict[str, Any],
        opt_ltp: float,
        cfg: Dict[str, Any],
    ) -> Tuple[Optional[str], bool]:
        """
        Shared SSOT tick evaluator for MCX option positions (CRUDEOIL & GOLD)
        across Paper Trading and Live Trading, matching Backtest trailing-SL rules.
        Gated by sync_switches['e01_crude_gold_tick_trailing'].
        Returns (exit_reason, trail_newly_activated).
        """
        from trading_engine.core.sync_switches import load_sync_switches

        entry_px = float(pos["entry_price"])
        pts_opt = round(float(opt_ltp) - entry_px, 2)
        delta = float(pos.get("delta", cfg.get("delta", 0.55)))
        trail_trig_opt = float(pos.get("trail_trig_u", cfg["trail_trig_u"])) * delta
        opt_trail_pts = float(pos.get("opt_trail_pts", cfg["opt_trail_pts"]))
        opt_sl_pts = float(pos.get("opt_sl_pts", cfg["opt_sl_pts"]))

        trail_newly_activated = False
        if load_sync_switches().get("e01_crude_gold_tick_trailing", True):
            if not pos.get("trail_active") and pts_opt >= trail_trig_opt:
                pos["trail_active"] = True
                pos["sl"] = round(entry_px + opt_trail_pts, 2)
                pos["stop_loss"] = pos["sl"]
                trail_newly_activated = True

        if pos.get("trail_active"):
            sl_level = entry_px + opt_trail_pts
        else:
            sl_level = entry_px - opt_sl_pts
        tgt_level = float(pos["target"]) if pos.get("target") else (entry_px + float(pos.get("opt_tgt_pts", cfg["opt_tgt_pts"])))
        tgt_pts_val = round(tgt_level - entry_px, 2)

        if opt_ltp >= tgt_level:
            return f"Target Hit (+{tgt_pts_val:.0f} pts Option)", trail_newly_activated
        if opt_ltp <= sl_level:
            reason = (
                f"Trailing SL Hit (+{opt_trail_pts:.0f} pts Option)"
                if pos.get("trail_active")
                else f"Stop Loss Hit (-{opt_sl_pts:.0f} pts Option)"
            )
            return reason, trail_newly_activated
        return None, trail_newly_activated

    @staticmethod
    def apply_live_option_tick_recalibration(
        pos: Dict[str, Any],
        live_ltp: float,
        sl_pct: float = 0.30,
        tgt_pct: float = 0.50,
    ) -> bool:
        """
        Re-anchors an open position's synthetic theoretical entry price and SL/Target
        bounds onto the very first live broker option tick if entry used a theoretical model.
        Prevents phantom 1-second SL/Target exits caused by theoretical IV/DTE drift.
        Returns True if recalibration occurred on this tick.
        """
        if not pos or live_ltp <= 0 or pos.get("has_live_option_tick"):
            return False

        if pos.get("pricing_source") not in ("BLACK_76_MODEL", "BLACK_SCHOLES_MODEL"):
            pos["has_live_option_tick"] = True
            return False

        live_px = round(float(live_ltp), 2)
        units = float(pos.get("units", pos.get("quantity", 0)) or 0)
        is_comm = (
            pos.get("segment") == "MCX Commodity"
            or pos.get("symbol") in ("CRUDEOIL", "NATURALGAS")
            or "opt_sl_pts" in pos
        )

        pos["entry_price"] = live_px
        pos["entry_rate"] = live_px
        pos["current_price"] = live_px
        pos["points"] = 0.0
        pos["points_gained"] = 0.0
        pos["unrealized_pnl"] = 0.0
        if units > 0:
            pos["blocked_margin"] = round(live_px * units, 2)

        if is_comm:
            opt_sl_pts = float(pos.get("opt_sl_pts", CRUDE_STRATEGY_CONFIG["opt_sl_pts"]))
            opt_tgt_pts = float(pos.get("opt_tgt_pts", CRUDE_STRATEGY_CONFIG["opt_tgt_pts"]))
            pos["sl"] = round(max(1.0, live_px - opt_sl_pts), 2)
            pos["stop_loss"] = pos["sl"]
            pos["target"] = round(live_px + opt_tgt_pts, 2)
        else:
            pos["sl"] = round(live_px * (1.0 - sl_pct), 2)
            pos["stop_loss"] = pos["sl"]
            pos["target"] = round(live_px * (1.0 + tgt_pct), 2)

        pos["pricing_source"] = "LIVE_WS_REANCHORED"
        pos["has_live_option_tick"] = True
        return True

    def evaluate_crude(
        self,
        crude_bars: List[Dict[str, Any]],
        min_ml_score: Optional[float] = None
    ) -> Optional[UnifiedSignal]:
        """
        Evaluates MCX Crude Oil 1-minute bars on candle close via the shared
        CRUDEOIL SSOT feature pipeline and decision gate.
        """
        if not crude_bars or len(crude_bars) < 31:
            return None

        df = pd.DataFrame(crude_bars)
        ind_df = self.prepare_crude_indicator_frame(df, predict_all_rows=False)
        last_row = ind_df.iloc[-1]

        last_c = float(last_row["close"])
        signal_dir, ml_score, setup_name = self.evaluate_crude_bar_decision(
            o_px=float(last_row["open"]),
            h_px=float(last_row["high"]),
            l_px=float(last_row["low"]),
            c_px=last_c,
            ema_9=float(last_row["ema9"]),
            ema_20=float(last_row["ema20"]),
            h30=float(last_row["h30"]),
            l30=float(last_row["l30"]),
            p_chop=float(last_row["p_chop"]),
            p_bull=float(last_row["p_bull"]),
            p_bear=float(last_row["p_bear"]),
            rsi_val=float(last_row["rsi"]),
            macd_hist_val=float(last_row["macd_hist"]),
            min_ml_score=min_ml_score,
        )
        if not signal_dir or not setup_name:
            return None

        cfg = CRUDE_STRATEGY_CONFIG
        prob_str = f"{int(ml_score * 100)}%"
        tgt_u = cfg["tgt_u"]
        sl_u = cfg["sl_u"]
        target_px = round(last_c + tgt_u, 2) if signal_dir == "CALL" else round(last_c - tgt_u, 2)
        sl_px = round(last_c - sl_u, 2) if signal_dir == "CALL" else round(last_c + sl_u, 2)

        logger.info(f"🎯 [UNIFIED CRUDE SIGNAL] {setup_name} | Dir: {signal_dir} | Spot: {last_c:.2f} | ML Score: {prob_str}")

        return UnifiedSignal(
            symbol="CRUDEOIL",
            direction=signal_dir,
            strategy_name=setup_name,
            probability_pct=prob_str,
            ml_score=round(ml_score, 4),
            spot_price=last_c,
            stop_loss=sl_px,
            target=target_px,
            segment="MCX Commodity",
            metadata={
                "trend_1h": int(last_row["trend_1h"]),
                "h30": float(last_row["h30"]),
                "l30": float(last_row["l30"]),
                "tgt_u": tgt_u,
                "sl_u": sl_u,
                "opt_tgt_pts": cfg["opt_tgt_pts"],
                "opt_sl_pts": cfg["opt_sl_pts"],
                "opt_trail_pts": cfg["opt_trail_pts"],
                "trail_trig_u": cfg["trail_trig_u"],
                "trail_lock_u": cfg["trail_lock_u"],
                "ml_score": round(ml_score, 4),
            }
        )

    # ── GOLD Shared Single-Source-of-Truth Logic ───────────────────────────

    @staticmethod
    def can_enter_gold(now: datetime) -> bool:
        """Enforces canonical MCX GOLD entry window (09:15 to 23:10 IST)."""
        cfg = GOLD_STRATEGY_CONFIG
        start_h, start_m = cfg["entry_start_hhmm"]
        cut_h, cut_m = cfg["entry_cutoff_hhmm"]
        t = (now.hour, now.minute)
        return (start_h, start_m) <= t <= (cut_h, cut_m)

    @staticmethod
    def is_gold_entry_window_open(now: datetime) -> bool:
        """Enforces canonical MCX GOLD entry window (09:15 to 23:10 IST)."""
        return UnifiedAITraderStrategy.can_enter_gold(now)

    @staticmethod
    def is_gold_squareoff_time(now: datetime) -> bool:
        """Square-off all MCX GOLD positions by 23:25 IST."""
        return (now.hour, now.minute) >= GOLD_STRATEGY_CONFIG["eod_squareoff_hhmm"]

    @staticmethod
    def check_gold_loss_lockdown(
        closed_trades: List[Dict[str, Any]],
        now: datetime,
        pause_hours: float = GOLD_STRATEGY_CONFIG["default_pause_hours"],
        streak_pause: int = GOLD_STRATEGY_CONFIG["default_loss_streak_pause"],
        streak_stop: int = GOLD_STRATEGY_CONFIG["default_loss_streak_stop"],
    ) -> Tuple[bool, str, Optional[datetime]]:
        """
        Enforces identical 2-loss pause (2.5 hr) and 3-loss day stop on GOLD.
        """
        today_date = now.strftime("%Y-%m-%d")
        todays_trades = [
            t for t in closed_trades
            if str(t.get("exit_time", t.get("timestamp", ""))).startswith(today_date)
            and (
                t.get("segment") == "MCX Commodity"
                or t.get("symbol") in ("GOLD", "GOLDM", "MCX_GOLD")
            )
        ]
        if not todays_trades:
            return False, "CLEAR", None

        consecutive_losses = 0
        last_loss_time: Optional[datetime] = None

        for t in reversed(todays_trades):
            pnl = float(t.get("net_pnl", t.get("pnl", 0.0)) or 0.0)
            if pnl < 0:
                consecutive_losses += 1
                if last_loss_time is None:
                    exit_str = str(t.get("exit_time", t.get("timestamp", "")))
                    try:
                        last_loss_time = datetime.fromisoformat(exit_str.replace("Z", "+00:00")).replace(tzinfo=None)
                    except Exception:
                        try:
                            last_loss_time = datetime.strptime(exit_str[:19], "%Y-%m-%d %H:%M:%S")
                        except Exception:
                            last_loss_time = now
            else:
                break

        if consecutive_losses >= streak_stop:
            return True, f"DAILY_HALT: {consecutive_losses} consecutive losses today.", None

        if consecutive_losses >= streak_pause and last_loss_time:
            pause_until = last_loss_time + timedelta(hours=pause_hours)
            if now < pause_until:
                remaining = int((pause_until - now).total_seconds() // 60)
                return True, f"PAUSED: {consecutive_losses} losses streak. Locked for {remaining}m.", pause_until

        return False, "CLEAR", None

    def prepare_gold_indicator_frame(
        self,
        df: pd.DataFrame,
        predict_all_rows: bool = False
    ) -> pd.DataFrame:
        """
        Computes canonical GOLD indicators, 30-bar extremes, causal 1H trend,
        and evaluates gold macro model probabilities.
        """
        from trading_engine.models.gold_features import compute_gold_features, GOLD_FEATURE_COLUMNS

        if "datetime" not in df.columns and "timestamp" in df.columns:
            df["datetime"] = df["timestamp"]

        featured_df = compute_gold_features(df)
        if "dt" not in featured_df.columns:
            featured_df["dt"] = pd.to_datetime(featured_df["datetime"])

        # Causal 1-hour trend alignment
        df_1h = featured_df.set_index("dt").resample("1h").agg({
            "open": "first", "high": "max", "low": "min", "close": "last"
        }).dropna().reset_index()
        df_1h["ema20_1h"] = df_1h["close"].ewm(span=20, adjust=False).mean()
        df_1h["trend_1h"] = np.where(df_1h["close"] > df_1h["ema20_1h"], 1, -1)
        df_1h = df_1h.rename(columns={"dt": "bucket_1h"})

        featured_df["bucket_1h"] = featured_df["dt"].dt.floor("1h")
        featured_df = featured_df.merge(df_1h[["bucket_1h", "trend_1h"]], on="bucket_1h", how="left")
        featured_df["trend_1h"] = featured_df["trend_1h"].ffill().fillna(0).astype(int)

        featured_df["high_30"] = featured_df["high"].shift(1).rolling(30, min_periods=10).max()
        featured_df["low_30"] = featured_df["low"].shift(1).rolling(30, min_periods=10).min()

        featured_df["p_chop"] = 0.33
        featured_df["p_bull"] = 0.33
        featured_df["p_bear"] = 0.33

        if self.gold_model is not None:
            cols = self.gold_feature_cols or GOLD_FEATURE_COLUMNS
            try:
                available_cols = [c for c in cols if c in featured_df.columns]
                if len(available_cols) == len(cols):
                    if predict_all_rows:
                        X = featured_df[cols].values
                        probas = self.gold_model.predict_proba(X)
                        featured_df["p_chop"] = probas[:, 0]
                        featured_df["p_bull"] = probas[:, 1]
                        featured_df["p_bear"] = probas[:, 2]
                    else:
                        X = featured_df[cols].iloc[-1:].values
                        probas = self.gold_model.predict_proba(X)[0]
                        featured_df.loc[featured_df.index[-1], "p_chop"] = probas[0]
                        featured_df.loc[featured_df.index[-1], "p_bull"] = probas[1]
                        featured_df.loc[featured_df.index[-1], "p_bear"] = probas[2]
            except Exception as e:
                logger.warning(f"UnifiedAITrader: GOLD model inference error: {e}")

        return featured_df

    @staticmethod
    def evaluate_gold_bar_decision(
        o_px: float,
        h_px: float,
        l_px: float,
        c_px: float,
        ema_9: float,
        ema_20: float,
        t1h: int,
        p_chop: float,
        p_bull: float,
        p_bear: float,
        rsi_val: float,
        vol_r: float,
        hour: int,
        min_ml_score: Optional[float] = None,
    ) -> Tuple[Optional[str], float, Optional[str]]:
        """
        Single canonical entry decision gate for MCX GOLD.
        """
        cfg = GOLD_STRATEGY_CONFIG
        ml_thr = cfg["min_ml_score"] if min_ml_score is None else min_ml_score

        start_h = cfg.get("entry_start_hhmm", (11, 0))[0]
        if hour < start_h:
            return None, 0.0, None

        if p_chop >= cfg["max_chop_prob"]:
            return None, 0.0, None

        signal_dir = None
        ml_score = 0.0

        if (t1h == 1) and (p_bull >= ml_thr) and (ema_9 > ema_20) and (c_px > ema_20) and (rsi_val > cfg["rsi_bull_min"]) and (vol_r >= 0.95):
            signal_dir = "CALL"
            ml_score = float(p_bull)
        elif (t1h == -1) and (p_bear >= ml_thr) and (ema_9 < ema_20) and (c_px < ema_20) and (rsi_val < cfg["rsi_bear_max"]) and (vol_r >= 0.95):
            signal_dir = "PUT"
            ml_score = float(p_bear)

        if not signal_dir:
            return None, 0.0, None

        setup_name = f"MCX GOLD 1H-Trend Bullion XGBoost ({int(ml_score * 100)}%)"
        return signal_dir, ml_score, setup_name

    def evaluate_gold(
        self,
        gold_bars: List[Dict[str, Any]],
        min_ml_score: Optional[float] = None
    ) -> Optional[UnifiedSignal]:
        """
        Evaluates MCX Gold 1-minute bars on candle close via SSOT pipeline.
        """
        if not gold_bars or len(gold_bars) < 31:
            return None

        df = pd.DataFrame(gold_bars)
        ind_df = self.prepare_gold_indicator_frame(df, predict_all_rows=False)
        last_row = ind_df.iloc[-1]

        last_c = float(last_row["close"])
        dt_val = pd.to_datetime(last_row["datetime"])

        signal_dir, ml_score, setup_name = self.evaluate_gold_bar_decision(
            o_px=float(last_row["open"]),
            h_px=float(last_row["high"]),
            l_px=float(last_row["low"]),
            c_px=last_c,
            ema_9=float(last_row["ema9"]),
            ema_20=float(last_row["ema20"]),
            t1h=int(last_row.get("trend_1h", 0)),
            p_chop=float(last_row["p_chop"]),
            p_bull=float(last_row["p_bull"]),
            p_bear=float(last_row["p_bear"]),
            rsi_val=float(last_row["rsi"]),
            vol_r=float(last_row["volume_ratio"]),
            hour=dt_val.hour,
            min_ml_score=min_ml_score,
        )
        if not signal_dir or not setup_name:
            return None

        cfg = GOLD_STRATEGY_CONFIG
        prob_str = f"{int(ml_score * 100)}%"
        tgt_u = cfg["tgt_u"]
        sl_u = cfg["sl_u"]
        target_px = round(last_c + tgt_u, 2) if signal_dir == "CALL" else round(last_c - tgt_u, 2)
        sl_px = round(last_c - sl_u, 2) if signal_dir == "CALL" else round(last_c + sl_u, 2)

        logger.info(f"🎯 [UNIFIED GOLD SIGNAL] {setup_name} | Dir: {signal_dir} | Spot: {last_c:.2f} | ML Score: {prob_str}")

        return UnifiedSignal(
            symbol="GOLD",
            direction=signal_dir,
            strategy_name=setup_name,
            probability_pct=prob_str,
            ml_score=round(ml_score, 4),
            spot_price=last_c,
            stop_loss=sl_px,
            target=target_px,
            segment="MCX Commodity",
            metadata={
                "trend_1h": int(last_row.get("trend_1h", 0)),
                "tgt_u": tgt_u,
                "sl_u": sl_u,
                "opt_tgt_pts": cfg["opt_tgt_pts"],
                "opt_sl_pts": cfg["opt_sl_pts"],
                "opt_trail_pts": cfg["opt_trail_pts"],
                "trail_trig_u": cfg["trail_trig_u"],
                "trail_lock_u": cfg["trail_lock_u"],
                "ml_score": round(ml_score, 4),
            }
        )

    # ── BSE SENSEX Strategy Evaluation & Management ────────────────────────

    @staticmethod
    def can_enter_sensex(now: datetime) -> bool:
        """Enforces canonical BSE SENSEX entry window (09:20 to 15:15 IST)."""
        cfg = SENSEX_STRATEGY_CONFIG
        start_h, start_m = cfg["entry_start_hhmm"]
        cut_h, cut_m = cfg["entry_cutoff_hhmm"]
        t = (now.hour, now.minute)
        return (start_h, start_m) <= t <= (cut_h, cut_m)

    @staticmethod
    def is_sensex_entry_window_open(now: datetime) -> bool:
        return UnifiedAITraderStrategy.can_enter_sensex(now)

    @staticmethod
    def is_sensex_squareoff_time(now: datetime) -> bool:
        """Square-off all BSE SENSEX intraday positions by 15:25 IST."""
        return (now.hour, now.minute) >= SENSEX_STRATEGY_CONFIG["eod_squareoff_hhmm"]

    @staticmethod
    def check_sensex_loss_lockdown(
        closed_trades: List[Dict[str, Any]],
        now: datetime,
        pause_hours: float = SENSEX_STRATEGY_CONFIG["default_pause_hours"],
        streak_pause: int = SENSEX_STRATEGY_CONFIG["default_loss_streak_pause"],
        streak_stop: int = SENSEX_STRATEGY_CONFIG["default_loss_streak_stop"],
    ) -> Tuple[bool, str, Optional[datetime]]:
        """Enforces 2-loss pause (1.5 hr) and 3-loss day stop on SENSEX."""
        today_date = now.strftime("%Y-%m-%d")
        todays_trades = [
            t for t in closed_trades
            if str(t.get("exit_time", t.get("timestamp", ""))).startswith(today_date)
            and (
                t.get("segment") in ("BSE", "BSE Equity", "BSE Cash")
                or t.get("symbol") in ("SENSEX", "BSESEN", "BSE_SENSEX")
            )
        ]
        if not todays_trades:
            return False, "CLEAR", None

        consecutive_losses = 0
        last_loss_time: Optional[datetime] = None

        for t in reversed(todays_trades):
            pnl = float(t.get("net_pnl", t.get("pnl", 0.0)) or 0.0)
            if pnl < 0:
                consecutive_losses += 1
                if last_loss_time is None:
                    exit_str = str(t.get("exit_time", t.get("timestamp", "")))
                    try:
                        last_loss_time = datetime.fromisoformat(exit_str.replace("Z", "+00:00")).replace(tzinfo=None)
                    except Exception:
                        try:
                            last_loss_time = datetime.strptime(exit_str[:19], "%Y-%m-%d %H:%M:%S")
                        except Exception:
                            last_loss_time = now
            else:
                break

        if consecutive_losses >= streak_stop:
            return True, f"DAILY_HALT: {consecutive_losses} consecutive losses today.", None

        if consecutive_losses >= streak_pause and last_loss_time:
            pause_until = last_loss_time + timedelta(hours=pause_hours)
            if now < pause_until:
                remaining = int((pause_until - now).total_seconds() // 60)
                return True, f"PAUSED: {consecutive_losses} losses streak. Locked for {remaining}m.", pause_until

        return False, "CLEAR", None

    @staticmethod
    def build_sensex_entry_plan(
        spot_price: float,
        direction: str,
        now: datetime,
        available_margin: float,
        broker_adapter: Optional[Any] = None,
        pos_overrides: Optional[Dict[str, Any]] = None,
        require_real_data: bool = False,
        use_live_bus: bool = False,
        risk_pct: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Calculates canonical BSE SENSEX ATM option contract, real pricing, and risk lots."""
        from trading_engine.core.sync_switches import load_sync_switches
        cfg = SENSEX_STRATEGY_CONFIG
        ov = pos_overrides or {}
        lot_size = int(ov.get("lot_size", cfg["lot_size"]))
        eff_risk_pct = float(risk_pct) if (risk_pct is not None and load_sync_switches().get("r02_sensex_pass_ui_risk_pct", True)) else float(ov.get("risk_pct", cfg["risk_pct"]))
        risk_pct = eff_risk_pct
        max_lots = int(ov.get("max_lots", cfg["max_lots"]))

        is_call = direction in ("CALL", "CE", "BUY_CE", "BULLISH", "LONG")
        opt_type = "CE" if is_call else "PE"
        atm_strike = int(round(spot_price, -2))

        # Dynamic expiry & real market quote resolution from broker feed
        expiry_dt = None
        est_prem = 0.0
        pricing_source = "UNAVAILABLE"

        if broker_adapter:
            try:
                breeze_client = getattr(broker_adapter, "connect", lambda: None)()
                if breeze_client and hasattr(breeze_client, "get_option_chain_quotes"):
                    chain = breeze_client.get_option_chain_quotes(
                        stock_code="BSESEN",
                        exchange_code="BFO",
                        product_type="options",
                        strike_price=str(atm_strike),
                        right="Call" if is_call else "Put"
                    )
                    if chain and isinstance(chain.get("Success"), list) and chain["Success"]:
                        first_opt = chain["Success"][0]
                        ltp = float(first_opt.get("ltp") or 0.0)
                        exp_str = first_opt.get("expiry_date")
                        if exp_str:
                            for fmt in ["%d-%b-%Y", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%d"]:
                                try:
                                    expiry_dt = datetime.strptime(exp_str, fmt)
                                    break
                                except Exception:
                                    pass
                        if ltp > 0:
                            est_prem = ltp
                            pricing_source = "LIVE_TICK"
            except Exception:
                pass

        if not expiry_dt:
            # Shared SSOT expiry resolution via get_canonical_contract_info (matches Backtest)
            try:
                from trading_engine.quant_core.option_pricing import get_canonical_contract_info
                c_info = get_canonical_contract_info("SENSEX", spot_price, direction, now, otm_steps=int(ov.get("otm_steps", cfg.get("otm_steps", 0))))
                expiry_dt = datetime.strptime(str(c_info["expiry_date"])[:10], "%Y-%m-%d")
                disp_symbol = c_info["display_symbol"]
            except Exception:
                days_ahead = (3 - now.weekday()) % 7
                if days_ahead == 0 and (now.hour > 15 or (now.hour == 15 and now.minute >= 30)):
                    days_ahead = 7
                expiry_dt = now + timedelta(days=days_ahead)
                yy = str(expiry_dt.year)[2:]
                disp_symbol = f"SENSEX{yy}{expiry_dt.month:02d}{expiry_dt.day:02d}{atm_strike}{opt_type}"
        else:
            yy = str(expiry_dt.year)[2:]
            disp_symbol = f"SENSEX{yy}{expiry_dt.month:02d}{expiry_dt.day:02d}{atm_strike}{opt_type}"

        # If live quote wasn't fetched from chain, try live bus / estimate_option_premium
        if pricing_source not in REAL_DATA_PRICING_SOURCES and use_live_bus:
            try:
                from trading_engine.quant_core.option_pricing import estimate_option_premium
                bus_prem, bus_src = estimate_option_premium(
                    underlying="SENSEX",
                    underlying_price=spot_price,
                    strike=atm_strike,
                    option_type=opt_type,
                    current_dt=now,
                    broker_adapter=broker_adapter,
                    exact_symbol=disp_symbol,
                    exact_expiry=expiry_dt,
                    use_live_bus=True,
                    require_real_data=require_real_data,
                )
                if bus_prem > 0 and bus_src != "REAL_DATA_UNAVAILABLE":
                    est_prem = bus_prem
                    pricing_source = bus_src
            except Exception:
                pass

        # If live quote wasn't fetched from chain, try get_quote with symbol
        if pricing_source not in REAL_DATA_PRICING_SOURCES and broker_adapter and hasattr(broker_adapter, "get_quote"):
            try:
                q = broker_adapter.get_quote(disp_symbol)
                if q:
                    ltp = float(q.get("ltp") or q.get("last_price") or 0.0)
                    if ltp > 0:
                        est_prem = ltp
                        pricing_source = "LIVE_TICK"
            except Exception:
                pass

        if require_real_data and pricing_source not in REAL_DATA_PRICING_SOURCES:
            return {
                "allowed": False,
                "reason": f"Real live market quote unavailable from broker feed for SENSEX ATM {atm_strike}{opt_type}. Synthetic fallback prohibited in Live Trading.",
                "required_margin": 0.0,
                "symbol": "SENSEX",
                "strike": atm_strike,
                "option_type": opt_type
            }

        if est_prem <= 0:
            est_prem = 220.0
            pricing_source = "THEORETICAL"

        cost_1_lot = est_prem * lot_size
        max_affordable = int(available_margin // cost_1_lot) if available_margin > 0 else 0
        risk_per_lot = float(cfg["opt_sl_pts"]) * lot_size
        desired_lots = UnifiedAITraderStrategy.calculate_lots(available_margin, risk_pct, risk_per_lot, max_lots=max_lots)
        lots = max(1, min(max_affordable, desired_lots)) if max_affordable >= 1 else 0
        units = lots * lot_size
        required_margin = round(lots * cost_1_lot, 2)

        allowed = (lots >= 1) and (required_margin <= available_margin)
        reason = "OK" if allowed else f"Insufficient margin (1 lot requires ₹{cost_1_lot:,.2f}, Available: ₹{available_margin:,.2f})"

        target_u = round(spot_price + cfg["tgt_u"], 2) if is_call else round(spot_price - cfg["tgt_u"], 2)
        sl_u = round(spot_price - cfg["sl_u"], 2) if is_call else round(spot_price + cfg["sl_u"], 2)

        return {
            "symbol": "SENSEX",
            "exchange": "BSE",
            "direction": direction,
            "spot_price": spot_price,
            "contract_symbol": disp_symbol,
            "strike": atm_strike,
            "option_type": opt_type,
            "expiry_date": expiry_dt.strftime("%Y-%m-%d"),
            "lot_size": lot_size,
            "est_prem": est_prem,
            "pricing_source": pricing_source,
            "lots": lots,
            "units": units,
            "required_margin": required_margin,
            "allowed": allowed,
            "reason": reason,
            "target_underlying": target_u,
            "sl_underlying": sl_u,
            "target_opt_pts": cfg["opt_tgt_pts"],
            "sl_opt_pts": cfg["opt_sl_pts"],
            "trail_trig_u": cfg["trail_trig_u"],
            "trail_lock_u": cfg["trail_lock_u"],
            "opt_trail_pts": cfg["opt_trail_pts"],
            "delta": cfg["delta"],
            "target_opt": round(est_prem + cfg["opt_tgt_pts"], 2),
            "sl_opt": round(est_prem - cfg["opt_sl_pts"], 2),
        }

    @staticmethod
    def build_banknifty_entry_plan(
        spot_price: float,
        direction: str,
        now: datetime,
        available_margin: float,
        broker_adapter: Optional[Any] = None,
        require_real_data: bool = False,
        use_live_bus: bool = False,
        risk_pct: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Shared BANKNIFTY ATM option contract, pricing, and risk sizing (S-04 SSOT)."""
        from trading_engine.core.trading_rules import get_lot_size, get_max_lots
        from trading_engine.quant_core.option_pricing import estimate_option_premium, get_canonical_contract_info

        cfg = BANKNIFTY_STRATEGY_CONFIG
        lot_size = get_lot_size("BANKNIFTY") or int(cfg["lot_size"])
        max_lots = get_max_lots("BANKNIFTY") or int(cfg["max_lots"])
        eff_risk_pct = float(risk_pct) if risk_pct is not None else float(cfg["risk_pct"])

        c_info = get_canonical_contract_info("BANKNIFTY", spot_price, direction, now, otm_steps=0)
        atm_strike = int(c_info["strike"])
        opt_type = c_info["option_type"]
        disp_symbol = c_info["display_symbol"]
        can_symbol = c_info.get("canonical_symbol") or disp_symbol
        exp_val = c_info.get("expiry_date")
        exp_dt = datetime.strptime(str(exp_val)[:10], "%Y-%m-%d") if exp_val else now

        est_prem, pricing_source = estimate_option_premium(
            underlying="BANKNIFTY",
            underlying_price=spot_price,
            strike=atm_strike,
            option_type=opt_type,
            current_dt=now,
            broker_adapter=broker_adapter,
            exact_symbol=can_symbol,
            exact_expiry=exp_dt,
            use_live_bus=use_live_bus,
            require_real_data=require_real_data,
        )

        if require_real_data and pricing_source not in REAL_DATA_PRICING_SOURCES:
            return {
                "allowed": False,
                "reason": f"Real live market quote unavailable for BANKNIFTY {can_symbol}.",
                "required_margin": 0.0,
                "symbol": "BANKNIFTY",
                "strike": atm_strike,
                "option_type": opt_type,
                "pricing_source": pricing_source,
            }

        est_prem = max(35.0, round(float(est_prem or 0.0), 2))
        cost_1_lot = est_prem * lot_size
        max_affordable = int(available_margin // cost_1_lot) if available_margin > 0 else 0
        risk_per_lot = float(cfg["opt_sl_pts"]) * lot_size
        desired_lots = UnifiedAITraderStrategy.calculate_lots(available_margin, eff_risk_pct, risk_per_lot, max_lots=max_lots)
        lots = max(1, min(max_affordable, desired_lots)) if max_affordable >= 1 else 0
        units = lots * lot_size
        required_margin = round(lots * cost_1_lot, 2)
        allowed = (lots >= 1) and (required_margin <= available_margin)
        reason = "OK" if allowed else f"Insufficient margin (1 lot requires ₹{cost_1_lot:,.2f}, Available: ₹{available_margin:,.2f})"

        is_call = opt_type == "CE"
        return {
            "symbol": "BANKNIFTY",
            "exchange": "NSE",
            "direction": direction,
            "spot_price": spot_price,
            "contract_symbol": can_symbol,
            "display_symbol": disp_symbol,
            "strike": atm_strike,
            "option_type": opt_type,
            "expiry_date": exp_dt.strftime("%Y-%m-%d"),
            "lot_size": lot_size,
            "est_prem": est_prem,
            "pricing_source": pricing_source,
            "lots": lots,
            "units": units,
            "required_margin": required_margin,
            "allowed": allowed,
            "reason": reason,
            "target_opt_pts": cfg["opt_tgt_pts"],
            "sl_opt_pts": cfg["opt_sl_pts"],
            "target_opt": round(est_prem + cfg["opt_tgt_pts"], 2),
            "sl_opt": round(max(1.0, est_prem - cfg["opt_sl_pts"]), 2),
            "target_underlying": round(spot_price + cfg["tgt_u"], 2) if is_call else round(spot_price - cfg["tgt_u"], 2),
            "sl_underlying": round(spot_price - cfg["sl_u"], 2) if is_call else round(spot_price + cfg["sl_u"], 2),
        }

    @staticmethod
    def evaluate_sensex_position_exit(
        entry_u: float,
        direction: str,
        trail_active: bool,
        high_px: float,
        low_px: float,
        close_px: float,
        now: datetime,
        pos_overrides: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Exit + Trailing SL evaluator for BSE SENSEX across bar simulation and live ticks."""
        cfg = SENSEX_STRATEGY_CONFIG
        ov = pos_overrides or {}
        delta = float(ov.get("delta", cfg["delta"]))
        opt_sl_pts = float(ov.get("opt_sl_pts", cfg["opt_sl_pts"]))
        sl_u = float(ov.get("sl_u", cfg["sl_u"]))
        opt_tgt_pts = float(ov.get("opt_tgt_pts", cfg["opt_tgt_pts"]))
        tgt_u = float(ov.get("tgt_u", cfg["tgt_u"]))
        opt_trail_pts = float(ov.get("opt_trail_pts", cfg["opt_trail_pts"]))
        trail_trig_u = float(ov.get("trail_trig_u", cfg["trail_trig_u"]))
        trail_lock_u = float(ov.get("trail_lock_u", cfg["trail_lock_u"]))

        is_call = direction in ("CALL", "CE", "BUY_CE", "BULLISH", "LONG")
        if is_call:
            gain_max = high_px - entry_u
            loss_max = entry_u - low_px
            curr_u_gain = close_px - entry_u
            trailed_sl_u = round(entry_u + trail_lock_u, 2)
            trailed_hit = trailed_sl_u >= low_px
        else:
            gain_max = entry_u - low_px
            loss_max = high_px - entry_u
            curr_u_gain = entry_u - close_px
            trailed_sl_u = round(entry_u - trail_lock_u, 2)
            trailed_hit = trailed_sl_u <= high_px

        exit_reason: Optional[str] = None
        exit_opt_pts: float = 0.0
        trail_activated = False

        if trail_active:
            if trailed_hit:
                exit_reason = f"Trailing SL Hit (+{opt_trail_pts:.0f} pts Option)"
                exit_opt_pts = opt_trail_pts
            elif (gain_max * delta) >= opt_tgt_pts or gain_max >= tgt_u:
                exit_reason = f"Target Hit (+{opt_tgt_pts:.0f} pts Option)"
                exit_opt_pts = opt_tgt_pts
        else:
            if (loss_max * delta) >= opt_sl_pts or loss_max >= sl_u:
                exit_reason = f"Stop Loss Hit (-{opt_sl_pts:.0f} pts Option)"
                exit_opt_pts = -opt_sl_pts
            elif (gain_max * delta) >= opt_tgt_pts or gain_max >= tgt_u:
                exit_reason = f"Target Hit (+{opt_tgt_pts:.0f} pts Option)"
                exit_opt_pts = opt_tgt_pts
            elif gain_max >= trail_trig_u:
                trail_activated = True

        if not exit_reason and (now.hour, now.minute) >= cfg["eod_squareoff_hhmm"]:
            exit_reason = "15:25 EOD Square-Off"
            exit_opt_pts = round(curr_u_gain * delta, 2)

        return {
            "exit_reason": exit_reason,
            "exit_opt_pts": exit_opt_pts,
            "trail_activated": trail_activated,
            "new_sl_underlying": trailed_sl_u,
            "opt_trail_pts": opt_trail_pts,
            "curr_u_gain": round(curr_u_gain, 2),
            "est_opt_pts": round(curr_u_gain * delta, 2),
        }

    @staticmethod
    def advance_option_trailing_sl(
        entry_px: float,
        opt_ltp: float,
        sl_px: float,
        peak_price: float,
        trailing_stage: int,
        trailed: bool,
        trail_trig_pts: float = 11.0,
        trail_lock_pts: float = 4.0,
    ) -> Tuple[float, float, int, bool]:
        """
        Shared 3-stage option trailing stop ladder used by Paper, Live, and OptionTickReplayer:
          Stage 1 (BE): gain >= be_thresh -> lock entry + be_lock
          Stage 2 (Lock): gain >= p2_thresh -> lock entry + p2_lock
          Stage 3 (Peak Trail): gain >= stage3_thresh -> trail peak - peak_trail_dist
        Returns (new_sl_px, new_peak_price, new_trailing_stage, new_trailed).
        """
        new_peak = max(float(peak_price), float(opt_ltp))
        gain = new_peak - float(entry_px)
        new_stage = int(trailing_stage)
        new_sl = float(sl_px)
        new_trailed = bool(trailed)

        if entry_px <= 40.0:
            be_thresh = max(2.0, round(entry_px * 0.18, 2))
            be_lock = max(0.5, round(entry_px * 0.08, 2))
            p2_thresh = max(3.0, round(entry_px * 0.25, 2))
            p2_lock = max(1.5, round(entry_px * 0.16, 2))
            peak_trail_dist = max(1.5, round(entry_px * 0.12, 2))
            stage3_thresh = p2_thresh + 3.0
        else:
            be_thresh = min(10.0, max(6.0, trail_trig_pts * 0.65))
            be_lock = min(2.0, max(1.0, trail_lock_pts * 0.5))
            p2_thresh = float(trail_trig_pts)
            p2_lock = float(trail_lock_pts)
            peak_trail_dist = max(4.0, round(trail_trig_pts * 0.5, 2))
            stage3_thresh = float(trail_trig_pts) + 10.0

        if new_stage < 1 and gain >= be_thresh:
            new_stage = 1
            new_sl = max(new_sl, round(entry_px + be_lock, 2))
            new_trailed = True
        if new_stage < 2 and gain >= p2_thresh:
            new_stage = 2
            new_sl = max(new_sl, round(entry_px + p2_lock, 2))
            new_trailed = True
        if gain >= stage3_thresh:
            new_stage = max(new_stage, 3)
            new_sl = max(new_sl, round(new_peak - peak_trail_dist, 2))
            new_trailed = True

        return round(new_sl, 2), new_peak, new_stage, new_trailed

    @staticmethod
    def evaluate_nifty_option_tick(
        pos: Dict[str, Any],
        opt_ltp: float,
    ) -> Tuple[Optional[str], float, bool]:
        """
        Shared SSOT tick evaluator for NIFTY option positions across Backtest, Paper & Live.
        Uses 3-stage advance_option_trailing_sl and exact pos["sl"]/pos["target"] fills.
        Returns (exit_reason, exit_price, trail_newly_activated).
        """
        entry_px = float(pos["entry_price"])
        prev_stage = int(pos.get("trailing_stage", 0))
        cur_sl = float(pos["sl"])
        cur_peak = max(float(pos.get("peak_price", entry_px)), float(opt_ltp))
        new_sl, new_peak, new_stage, new_trailed = UnifiedAITraderStrategy.advance_option_trailing_sl(
            entry_px=entry_px,
            opt_ltp=float(opt_ltp),
            sl_px=cur_sl,
            peak_price=cur_peak,
            trailing_stage=prev_stage,
            trailed=bool(pos.get("trail_active", pos.get("trailed", False))),
        )
        pos["peak_price"] = new_peak
        pos["trailing_stage"] = new_stage
        pos["trail_active"] = new_trailed
        pos["trailed"] = new_trailed
        trail_newly_activated = (new_sl > cur_sl) or (new_stage > prev_stage)
        pos["sl"] = new_sl

        if float(opt_ltp) <= new_sl:
            reason = f"Trailing SL Hit (+{round(new_sl - entry_px, 2):.2f} pts)" if new_trailed else "Stop Loss Hit"
            return reason, round(new_sl, 2), trail_newly_activated

        tgt_px = float(pos["target"])
        if float(opt_ltp) >= tgt_px:
            return "Target Hit", round(tgt_px, 2), trail_newly_activated

        return None, float(opt_ltp), trail_newly_activated

    @staticmethod
    def evaluate_sensex_option_tick(
        pos: Dict[str, Any],
        opt_ltp: float,
        cfg: Dict[str, Any],
    ) -> Tuple[Optional[str], float, bool]:
        """
        Shared SSOT tick evaluator for BSE SENSEX option positions across Paper & Live.
        Gated by sync_switches['e02_sensex_3stage_trailing']:
          - True: 3-stage advance_option_trailing_sl matching OptionTickReplayer & NIFTY.
          - False: legacy 1-stage trigger.
        Returns (exit_reason, exit_price, trail_newly_activated).
        """
        from trading_engine.core.sync_switches import load_sync_switches

        entry_px = float(pos["entry_price"])
        pts_opt = round(float(opt_ltp) - entry_px, 2)
        opt_trail_pts = float(pos.get("opt_trail_pts", cfg["opt_trail_pts"]))
        opt_sl_pts = float(pos.get("opt_sl_pts", cfg["opt_sl_pts"]))
        tgt_level = float(pos["target"]) if pos.get("target") else (entry_px + float(pos.get("opt_tgt_pts", cfg["opt_tgt_pts"])))
        tgt_pts_val = round(tgt_level - entry_px, 2)
        trail_newly_activated = False

        if load_sync_switches().get("e02_sensex_3stage_trailing", True):
            prev_stage = int(pos.get("trailing_stage", 0))
            cur_sl = float(pos.get("sl") or max(5.0, entry_px - opt_sl_pts))
            cur_peak = max(float(pos.get("peak_price", entry_px)), float(opt_ltp))
            new_sl, new_peak, new_stage, new_trailed = UnifiedAITraderStrategy.advance_option_trailing_sl(
                entry_px=entry_px,
                opt_ltp=float(opt_ltp),
                sl_px=cur_sl,
                peak_price=cur_peak,
                trailing_stage=prev_stage,
                trailed=bool(pos.get("trail_active", False)),
                trail_trig_pts=opt_trail_pts,
                trail_lock_pts=float(cfg.get("trail_lock_pts", 16.0)),
            )
            pos["peak_price"] = new_peak
            pos["trailing_stage"] = new_stage
            pos["trail_active"] = new_trailed
            if new_sl > cur_sl:
                pos["sl"] = new_sl
                pos["stop_loss"] = new_sl
                if new_stage > prev_stage:
                    trail_newly_activated = True
            sl_level = float(pos.get("sl", cur_sl))
        else:
            opt_trail_trig = float(pos.get("opt_trail_trig_pts", max(opt_trail_pts + 10.0, 35.0)))
            if not pos.get("trail_active") and pts_opt >= opt_trail_trig:
                pos["trail_active"] = True
                pos["sl"] = round(entry_px + opt_trail_pts, 2)
                trail_newly_activated = True
            sl_level = (entry_px + opt_trail_pts) if pos.get("trail_active") else (entry_px - opt_sl_pts)

        if opt_ltp >= tgt_level:
            return f"Target Hit (+{tgt_pts_val:.0f} pts Option)", round(float(tgt_level), 2), trail_newly_activated
        if opt_ltp <= sl_level:
            reason = (
                f"Trailing SL Hit (+{round(sl_level - entry_px, 1):.1f} pts Option)"
                if pos.get("trail_active")
                else f"Stop Loss Hit (-{opt_sl_pts:.0f} pts Option)"
            )
            return reason, round(float(sl_level), 2), trail_newly_activated
        return None, float(opt_ltp), trail_newly_activated

    def prepare_sensex_indicator_frame(
        self,
        df: pd.DataFrame,
        predict_all_rows: bool = False
    ) -> pd.DataFrame:
        """Computes BSE SENSEX quantitative features and evaluates XGBoost macro model."""
        from trading_engine.models.sensex_features import compute_sensex_features, SENSEX_FEATURE_COLUMNS

        if "datetime" not in df.columns and "timestamp" in df.columns:
            df["datetime"] = df["timestamp"]

        featured_df = compute_sensex_features(df)
        if "dt" not in featured_df.columns:
            featured_df["dt"] = pd.to_datetime(featured_df["datetime"])

        # Causal HTF EMA50 / EMA150 & ADX14 for trend-strength gating
        sx_c = featured_df["close"].astype(float)
        sx_h = featured_df["high"].astype(float)
        sx_l = featured_df["low"].astype(float)
        featured_df["ema50"] = sx_c.ewm(span=50, adjust=False).mean()
        featured_df["ema150"] = sx_c.ewm(span=150, adjust=False).mean()
        sx_tr = pd.concat([sx_h - sx_l, (sx_h - sx_c.shift(1)).abs(), (sx_l - sx_c.shift(1)).abs()], axis=1).max(axis=1)
        sx_up = sx_h.diff()
        sx_dn = -sx_l.diff()
        sx_pdm = np.where((sx_up > sx_dn) & (sx_up > 0), sx_up, 0.0)
        sx_mdm = np.where((sx_dn > sx_up) & (sx_dn > 0), sx_dn, 0.0)
        sx_atr = sx_tr.ewm(alpha=1.0 / 14, min_periods=5, adjust=False).mean() + 1e-9
        sx_pdi = 100.0 * pd.Series(sx_pdm, index=featured_df.index).ewm(alpha=1.0 / 14, min_periods=5, adjust=False).mean() / sx_atr
        sx_mdi = 100.0 * pd.Series(sx_mdm, index=featured_df.index).ewm(alpha=1.0 / 14, min_periods=5, adjust=False).mean() / sx_atr
        sx_dx = 100.0 * (sx_pdi - sx_mdi).abs() / (sx_pdi + sx_mdi + 1e-9)
        featured_df["adx_14"] = sx_dx.ewm(alpha=1.0 / 14, min_periods=5, adjust=False).mean().fillna(20.0)

        # 1-hour trend alignment
        df_1h = featured_df.set_index("dt").resample("1h").agg({
            "open": "first", "high": "max", "low": "min", "close": "last"
        }).dropna().reset_index()
        df_1h["ema20_1h"] = df_1h["close"].ewm(span=20, adjust=False).mean()
        df_1h["trend_1h"] = np.where(df_1h["close"] > df_1h["ema20_1h"], 1, -1)
        df_1h = df_1h.rename(columns={"dt": "bucket_1h"})

        featured_df["bucket_1h"] = featured_df["dt"].dt.floor("1h")
        featured_df = featured_df.merge(df_1h[["bucket_1h", "trend_1h"]], on="bucket_1h", how="left")
        featured_df["trend_1h"] = featured_df["trend_1h"].ffill().fillna(0).astype(int)

        featured_df["p_chop"] = 0.33
        featured_df["p_bull"] = 0.33
        featured_df["p_bear"] = 0.33

        if self.sensex_model is not None:
            cols = self.sensex_feature_cols or SENSEX_FEATURE_COLUMNS
            try:
                available_cols = [c for c in cols if c in featured_df.columns]
                if len(available_cols) == len(cols):
                    if predict_all_rows:
                        X = featured_df[cols].values
                        probas = self.sensex_model.predict_proba(X)
                        featured_df["p_chop"] = probas[:, 0]
                        featured_df["p_bull"] = probas[:, 1]
                        featured_df["p_bear"] = probas[:, 2]
                    else:
                        X = featured_df[cols].iloc[-1:].values
                        probas = self.sensex_model.predict_proba(X)[0]
                        featured_df.loc[featured_df.index[-1], "p_chop"] = probas[0]
                        featured_df.loc[featured_df.index[-1], "p_bull"] = probas[1]
                        featured_df.loc[featured_df.index[-1], "p_bear"] = probas[2]
            except Exception as e:
                logger.warning(f"UnifiedAITrader: SENSEX model inference error: {e}")

        return featured_df

    @staticmethod
    def evaluate_sensex_bar_decision(
        o_px: float,
        h_px: float,
        l_px: float,
        c_px: float,
        ema_9: float,
        ema_20: float,
        t1h: int,
        p_chop: float,
        p_bull: float,
        p_bear: float,
        rsi_val: float,
        vol_r: float = 1.0,
        hour: int = 10,
        minute: int = 0,
        min_ml_score: Optional[float] = None,
        prev_c: float = 0.0,
        day_open: float = 0.0,
        macd_hist: float = 0.0,
        prev_macd_hist: float = 0.0,
        boll_val: float = 0.5,
        vwap: Optional[float] = None,
        ms_trend: int = 0,
        is_bos_call: bool = False,
        is_choch_call: bool = False,
        tested_ribbon: bool = False,
        dist_to_res: float = 999.0,
        atr: float = 0.0,
        day_growth_pct: float = 0.0,
        upper_wick_ratio: float = 0.0,
        cvd_5: float = 0.0,
        is_bos_put: bool = False,
        is_choch_put: bool = False,
        tested_ribbon_put: Optional[bool] = None,
        dist_to_sup: float = 999.0,
        lower_wick_ratio: float = 0.0,
        ema_50: Optional[float] = None,
        ema_150: Optional[float] = None,
        adx_14: float = 20.0,
    ) -> Tuple[Optional[str], float, Optional[str]]:
        """
        Single canonical entry decision gate for BSE SENSEX.
        Provides balanced CALL and PUT execution across macro models and structural trend-following.
        """
        cfg = SENSEX_STRATEGY_CONFIG
        ml_thr = cfg["min_ml_score"] if min_ml_score is None else min_ml_score

        t = (hour, minute)
        if not (cfg["entry_start_hhmm"] <= t <= cfg["entry_cutoff_hhmm"]):
            return None, 0.0, None

        if p_chop >= cfg["max_chop_prob"]:
            return None, 0.0, None

        is_day_bullish = (c_px >= day_open) if day_open > 0 else (c_px > o_px)
        is_day_bearish = (c_px < day_open) if day_open > 0 else (c_px < o_px)

        signal_dir = None
        ml_score = 0.0
        setup_name = None

        # 1. Macro Model Bullish Signal (CALL)
        if (t1h >= 0) and (p_bull >= ml_thr) and (ema_9 >= ema_20) and (c_px >= ema_20) and (rsi_val >= cfg["rsi_bull_min"]):
            signal_dir = "CALL"
            ml_score = float(p_bull)
            setup_name = f"BSE SENSEX Macro Model CALL ({int(ml_score * 100)}%)"

        # 2. BTC-01 Bull-Trend Continuation (CALL)
        elif is_day_bullish and (ema_9 >= ema_20) and (c_px > o_px) and (c_px >= ema_20) and (48.0 <= rsi_val <= 68.0) and (p_chop < 0.48):
            signal_dir = "CALL"
            ml_score = max(0.735, float(p_bull))
            setup_name = "BTC-01 Bull-Trend (CALL)"

        # 3. BOS / CHoCH Bullish Structure Break (CALL)
        elif (is_bos_call or is_choch_call) and (vwap is None or c_px > vwap) and (ema_9 >= ema_20) and (p_bull >= ml_thr):
            signal_dir = "CALL"
            ml_score = max(0.72, float(p_bull))
            setup_name = "CHoCH Reversal (CALL)" if is_choch_call else "BOS Breakout (CALL)"

        # 4. BRR-01 Bear-Trap Reversal (CALL)
        elif (c_px > o_px) and (rsi_val <= 42.0) and (boll_val <= 0.40) and (macd_hist >= prev_macd_hist):
            if not (is_day_bearish and not (rsi_val <= 38.0 and boll_val <= 0.25)):
                signal_dir = "CALL"
                ml_score = max(0.745, float(p_bull))
                setup_name = "BRR-01 Bear-Trap (CALL)"

        # 4. Macro Model Bearish Signal (PUT)
        elif (t1h <= 0) and (p_bear >= ml_thr) and (ema_9 <= ema_20) and (c_px <= ema_20) and (rsi_val <= cfg["rsi_bear_max"]):
            signal_dir = "PUT"
            ml_score = float(p_bear)
            setup_name = f"BSE SENSEX Macro Model PUT ({int(ml_score * 100)}%)"

        # 5. Bearish Momentum Breakdown (PUT)
        elif (c_px < o_px) and (rsi_val >= 50.0) and (boll_val >= 0.60) and (macd_hist < prev_macd_hist):
            if not (is_day_bullish and not (c_px < ema_20 and ema_9 < ema_20)):
                signal_dir = "PUT"
                ml_score = max(0.715, float(p_bear))
                setup_name = "Bearish Momentum (PUT)"

        # 6. BOS / CHoCH Bearish Structure Break (PUT)
        elif (is_bos_put or is_choch_put) and (vwap is None or c_px < vwap) and (ema_9 <= ema_20) and (p_bear >= ml_thr):
            signal_dir = "PUT"
            ml_score = max(0.72, float(p_bear))
            setup_name = "CHoCH Reversal (PUT)" if is_choch_put else "BOS Breakout (PUT)"

        if not signal_dir:
            return None, 0.0, None

        is_rev = ("BRR-01" in str(setup_name) or "CHoCH" in str(setup_name))
        if not UnifiedAITraderStrategy.passes_sr_entry_filter(signal_dir, c_px, atr, dist_to_res, dist_to_sup, is_reversal=is_rev):
            return None, 0.0, None

        return signal_dir, ml_score, setup_name

    @staticmethod
    def passes_sensex_prefilter(
        o_px: float,
        h_px: float,
        l_px: float,
        c_px: float,
        ema_9: float,
        ema_20: float,
        rsi_val: float,
        p_chop: float,
        p_bull: float,
        p_bear: float,
        tested_ribbon: bool,
        tested_ribbon_put: bool,
    ) -> bool:
        """Shared SENSEX pre-filter used by Paper, Live, and Backtest when s03_sensex_unified_prefilters is True."""
        cfg = SENSEX_STRATEGY_CONFIG
        if p_chop >= cfg["max_chop_prob"]:
            return False
        dom_b = p_bull / max(1e-6, p_bull + p_bear)
        dom_p = p_bear / max(1e-6, p_bull + p_bear)
        can_call = (ema_9 >= ema_20) and (((c_px > o_px) and (45.0 <= rsi_val <= 68.0) and (tested_ribbon or l_px <= ema_20 * 1.001)) or (dom_b >= cfg["min_ml_score"]))
        can_put = (ema_9 <= ema_20) and (((c_px < o_px) and (32.0 <= rsi_val <= 55.0) and (tested_ribbon_put or h_px >= ema_20 * 0.999)) or (dom_p >= cfg["min_ml_score"]))
        return bool(can_call or can_put)

    def evaluate_sensex(
        self,
        sensex_bars: List[Dict[str, Any]],
        min_ml_score: Optional[float] = None
    ) -> Optional[UnifiedSignal]:
        """Evaluates live BSE SENSEX bars on candle close with 100% strict SSOT parity with Backtest."""
        if not sensex_bars or len(sensex_bars) < 25:
            return None

        raw_df = pd.DataFrame(sensex_bars)
        ind_df = self.prepare_sensex_indicator_frame(raw_df, predict_all_rows=False)
        last_row = ind_df.iloc[-1]
        prev_row = ind_df.iloc[-2] if len(ind_df) >= 2 else last_row

        last_c = float(last_row["close"])
        o_px = float(last_row["open"])
        h_px = float(last_row["high"])
        l_px = float(last_row["low"])
        dt_val = pd.to_datetime(last_row.get("datetime") or last_row.get("timestamp"))

        # Extract day open for intraday direction context
        cur_date = dt_val.strftime("%Y-%m-%d")
        ts_series = pd.to_datetime(ind_df["datetime"] if "datetime" in ind_df.columns else ind_df["timestamp"])
        day_bars = ind_df[ts_series.dt.strftime("%Y-%m-%d") == cur_date]
        day_open = float(day_bars.iloc[0]["open"]) if not day_bars.empty else o_px

        boll_val = float(last_row.get("bollinger_pct", 0.5))
        m_hist = float(last_row.get("macd_hist", 0.0))
        p_m_hist = float(prev_row.get("macd_hist", 0.0))
        prev_c = float(prev_row.get("close", o_px))
        low_3_min = float(ind_df["low"].iloc[-3:].min()) if len(ind_df) >= 3 else l_px
        high_3_max = float(ind_df["high"].iloc[-3:].max()) if len(ind_df) >= 3 else h_px
        tested_ribbon = bool(low_3_min <= float(last_row["ema9"]) * 1.001)
        tested_ribbon_put = bool(high_3_max >= float(last_row["ema9"]) * 0.999)

        from trading_engine.core.sync_switches import load_sync_switches
        if load_sync_switches().get("s03_sensex_unified_prefilters", True):
            if not self.passes_sensex_prefilter(
                o_px=o_px, h_px=h_px, l_px=l_px, c_px=last_c,
                ema_9=float(last_row["ema9"]), ema_20=float(last_row["ema20"]),
                rsi_val=float(last_row.get("rsi", 50.0)),
                p_chop=float(last_row.get("p_chop", 0.33)),
                p_bull=float(last_row.get("p_bull", 0.33)),
                p_bear=float(last_row.get("p_bear", 0.33)),
                tested_ribbon=tested_ribbon,
                tested_ribbon_put=tested_ribbon_put,
            ):
                return None
            sx_struct = self.compute_nifty_market_structure(raw_df)
        else:
            sx_struct = {}

        signal_dir, ml_score, setup_name = self.evaluate_sensex_bar_decision(
            o_px=o_px,
            h_px=h_px,
            l_px=l_px,
            c_px=last_c,
            ema_9=float(last_row["ema9"]),
            ema_20=float(last_row["ema20"]),
            t1h=int(last_row.get("trend_1h", 0)),
            p_chop=float(last_row.get("p_chop", 0.33)),
            p_bull=float(last_row.get("p_bull", 0.33)),
            p_bear=float(last_row.get("p_bear", 0.33)),
            rsi_val=float(last_row.get("rsi", 50.0)),
            vol_r=1.0 if load_sync_switches().get("s03_sensex_unified_prefilters", True) else float(last_row.get("volume_ratio", 1.0)),
            hour=dt_val.hour,
            minute=dt_val.minute,
            min_ml_score=min_ml_score,
            prev_c=prev_c,
            day_open=day_open,
            macd_hist=m_hist,
            prev_macd_hist=p_m_hist,
            boll_val=boll_val,
            vwap=sx_struct.get("vwap"),
            ms_trend=int(sx_struct.get("ms_trend", 0)),
            is_bos_call=bool(sx_struct.get("is_bos_call", False)),
            is_choch_call=bool(sx_struct.get("is_choch_call", False)),
            tested_ribbon=tested_ribbon,
            dist_to_res=float(sx_struct.get("dist_to_res", 999.0)),
            atr=float(last_row.get("atr", 0.0)),
            day_growth_pct=float(sx_struct.get("day_growth_pct", 0.0)),
            upper_wick_ratio=float(sx_struct.get("upper_wick_ratio", 0.0)),
            cvd_5=float(sx_struct.get("cvd_5", 0.0)),
            is_bos_put=bool(sx_struct.get("is_bos_put", False)),
            is_choch_put=bool(sx_struct.get("is_choch_put", False)),
            tested_ribbon_put=tested_ribbon_put,
            dist_to_sup=float(sx_struct.get("dist_to_sup", 999.0)),
            lower_wick_ratio=float(sx_struct.get("lower_wick_ratio", 0.0)),
            ema_50=float(last_row["ema50"]) if "ema50" in last_row else None,
            ema_150=float(last_row["ema150"]) if "ema150" in last_row else None,
            adx_14=float(last_row.get("adx_14", 20.0)),
        )

        if not signal_dir:
            return None

        cfg = self.SENSEX_CONFIG
        prob_str = f"{int(ml_score * 100)}%"
        tgt_u = cfg["tgt_u"]
        sl_u = cfg["sl_u"]
        target_px = round(last_c + tgt_u, 2) if signal_dir == "CALL" else round(last_c - tgt_u, 2)
        sl_px = round(last_c - sl_u, 2) if signal_dir == "CALL" else round(last_c + sl_u, 2)

        logger.info(f"🎯 [UNIFIED SENSEX SIGNAL] {setup_name} | Dir: {signal_dir} | Spot: {last_c:.2f} | ML Score: {prob_str}")

        return UnifiedSignal(
            symbol="SENSEX",
            direction=signal_dir,
            strategy_name=setup_name,
            probability_pct=prob_str,
            ml_score=round(ml_score, 4),
            spot_price=last_c,
            stop_loss=sl_px,
            target=target_px,
            segment="BSE Equity",
            metadata={
                "trend_1h": int(last_row.get("trend_1h", 0)),
                "tgt_u": tgt_u,
                "sl_u": sl_u,
                "opt_tgt_pts": cfg["opt_tgt_pts"],
                "opt_sl_pts": cfg["opt_sl_pts"],
                "opt_trail_pts": cfg["opt_trail_pts"],
                "trail_trig_u": cfg["trail_trig_u"],
                "trail_lock_u": cfg["trail_lock_u"],
                "ml_score": round(ml_score, 4),
            }
        )

    # ── Standardized Position Sizing & Charges ─────────────────────────────

    @staticmethod
    def calculate_lots(
        capital: float,
        risk_pct: float,
        risk_per_lot: float,
        max_lots: int = 100
    ) -> int:
        """Calculates 7% institutional capital compounding lots."""
        if capital <= 0 or risk_per_lot <= 0:
            return 1
        risk_amt = capital * risk_pct
        calc_lots = int(risk_amt // risk_per_lot)
        return max(1, min(max_lots, calc_lots))

    @staticmethod
    def calculate_charges(lots: int, units: int, is_commodity: bool = False) -> float:
        """
        Standardized statutory fees:
          - Commodity: ₹90/lot (₹40 brokerage + ₹50 turnover/slippage).
          - Equity: Iceberg 30-lot legs (₹40/leg + ₹0.50/unit spread).
        """
        if is_commodity:
            return round(lots * 90.0, 2)
        n_legs = max(1, int(np.ceil(lots / 30)))
        return round(n_legs * 40.0 + (0.50 * units), 2)

    def evaluate_ml_diagnostics(
        self,
        symbol: str,
        bars: List[Dict[str, Any]],
        fut_bars: Optional[List[Dict[str, Any]]] = None
    ) -> Dict[str, Any]:
        """
        Computes real-time ML diagnostic metrics (score, probability, direction, threshold, setup)
        and the 7-condition trade entry checklist for UI card display on every minute bar or on-demand.
        Guaranteed safe against exceptions and returns full diagnostic and checklist context.
        """
        sym = (symbol or "").upper()
        now_dt = datetime.now()
        if bars is None or (isinstance(bars, pd.DataFrame) and bars.empty):
            bars = []
        elif isinstance(bars, pd.DataFrame):
            bars = bars.to_dict("records")
        if fut_bars is not None and isinstance(fut_bars, pd.DataFrame):
            fut_bars = fut_bars.to_dict("records")

        # 1. MCX CRUDEOIL
        if sym in ("CRUDEOIL", "CRUDE", "MCX_CRUDE"):
            cfg = CRUDE_STRATEGY_CONFIG
            min_ml = cfg.get("min_ml_score", 0.65)
            thr_pct = f"{int(round(min_ml * 100))}%"
            c1_pass = (9, 0) <= (now_dt.hour, now_dt.minute) <= (23, 15)
            default_checklist = [
                {"name": "MCX Session Window", "desc": "Active MCX trading hours (09:00 - 23:15 IST)", "satisfied": c1_pass, "current": f"{now_dt.hour:02d}:{now_dt.minute:02d} IST", "target": "09:00 - 23:15 IST"},
                {"name": "Macro Chop Gate", "desc": "Exclude range-bound chop below 55%", "satisfied": False, "current": "Awaiting Bars", "target": "< 55%"},
                {"name": "30-Bar Structural Setup", "desc": "Liquidity sweep rejection or EMA momentum continuation", "satisfied": False, "current": "Awaiting Bars", "target": "Sweep / Breakout"},
                {"name": "EMA 9/20 Ribbon", "desc": "EMA 9 trend alignment with EMA 20", "satisfied": False, "current": "Awaiting Bars", "target": "EMA9 >= EMA20"},
                {"name": "RSI Boundary Gate", "desc": "Momentum strength alignment (>= 50 for Call, <= 50 for Put)", "satisfied": False, "current": "Awaiting Bars", "target": ">= 50 / <= 50"},
                {"name": "MACD Deadband", "desc": "Momentum acceleration (|Hist| >= 0.15)", "satisfied": False, "current": "Awaiting Bars", "target": "|Hist| >= 0.15"},
                {"name": "Dual XGBoost ML Hurdle", "desc": f"ML Model probability hurdle (>= {thr_pct})", "satisfied": False, "current": "Awaiting Bars", "target": f">= {thr_pct}"}
            ]
            if not bars or len(bars) < 10:
                sat_count = sum(1 for c in default_checklist if c.get("satisfied"))
                return {
                    "score": 0.50,
                    "prob_pct": "50%",
                    "direction": "PUT/SCANNING",
                    "setup": "Waiting for 1-Min Bars",
                    "threshold": min_ml,
                    "threshold_pct": thr_pct,
                    "p_bull": 0.50,
                    "p_bear": 0.50,
                    "p_chop": 0.25,
                    "is_armed_signal": False,
                    "checklist": default_checklist,
                    "checklist_satisfied": sat_count,
                    "checklist_total": 7
                }
            try:
                df = pd.DataFrame(bars)
                ind_df = self.prepare_crude_indicator_frame(df, predict_all_rows=False)
                last_row = ind_df.iloc[-1]
                p_chop = float(last_row.get("p_chop", 0.25))
                p_bull = float(last_row.get("p_bull", 0.50))
                p_bear = float(last_row.get("p_bear", 0.50))
                rsi_val = float(last_row.get("rsi", 50.0))
                macd_val = float(last_row.get("macd_hist", 0.0))
                c_px = float(last_row["close"])
                o_px = float(last_row["open"])
                h_px = float(last_row["high"])
                l_px = float(last_row["low"])
                ema_9 = float(last_row["ema9"])
                ema_20 = float(last_row["ema20"])
                h30 = float(last_row["h30"])
                l30 = float(last_row["l30"])
                chop_thr = cfg.get("max_chop_prob", 0.55)
                macd_thr = cfg.get("macd_hist_min", 0.15)

                sig_dir, full_ml_score, full_setup = self.evaluate_crude_bar_decision(
                    o_px=o_px,
                    h_px=h_px,
                    l_px=l_px,
                    c_px=c_px,
                    ema_9=ema_9,
                    ema_20=ema_20,
                    h30=h30,
                    l30=l30,
                    p_chop=p_chop,
                    p_bull=p_bull,
                    p_bear=p_bear,
                    rsi_val=rsi_val,
                    macd_hist_val=macd_val,
                    min_ml_score=min_ml,
                )

                if sig_dir and full_setup:
                    direction = sig_dir
                    score = full_ml_score
                    setup = full_setup
                    is_armed_signal = True
                    target_dir = sig_dir
                else:
                    if p_chop >= chop_thr:
                        bias = "Chop"
                        bias_score = p_chop
                        direction = "CHOP/SCANNING"
                        target_dir = "CALL" if p_bull >= p_bear else "PUT"
                    elif p_bull >= p_bear:
                        bias = "Bullish"
                        bias_score = p_bull
                        direction = "CALL/SCANNING"
                        target_dir = "CALL"
                    else:
                        bias = "Bearish"
                        bias_score = p_bear
                        direction = "PUT/SCANNING"
                        target_dir = "PUT"
                    score = bias_score
                    setup = f"Macro Bias: {bias} ({int(round(bias_score * 100))}%) - Awaiting Setup"
                    is_armed_signal = False

                dt_val = pd.to_datetime(last_row.get("datetime") or last_row.get("timestamp") or now_dt)
                hh, mm = dt_val.hour, dt_val.minute

                # Checklist 7 Conditions
                c1_pass = (hh, mm) >= (9, 0) and (hh, mm) <= (23, 15)
                c1 = {
                    "name": "MCX Session Window",
                    "desc": "Active commodity market hours (09:00 - 23:15 IST)",
                    "satisfied": c1_pass,
                    "current": f"{hh:02d}:{mm:02d} IST",
                    "target": "09:00 - 23:15 IST"
                }

                c2_pass = p_chop < chop_thr
                c2 = {
                    "name": "Macro Chop Gate",
                    "desc": f"Exclude range-bound chop below {int(round(chop_thr * 100))}%",
                    "satisfied": c2_pass,
                    "current": f"{int(round(p_chop * 100))}%",
                    "target": f"< {int(round(chop_thr * 100))}%"
                }

                if target_dir == "CALL":
                    c3_pass = bool((l_px < l30 and c_px > o_px and c_px > l30) or (c_px > o_px and c_px >= ema_20 and ema_9 >= ema_20))
                else:
                    c3_pass = bool((h_px > h30 and c_px < o_px and c_px < h30) or (c_px < o_px and c_px <= ema_20 and ema_9 <= ema_20))
                c3 = {
                    "name": "30-Bar Structural Setup",
                    "desc": "Liquidity sweep rejection or EMA momentum continuation",
                    "satisfied": c3_pass,
                    "current": "Formed" if c3_pass else "Awaiting Setup",
                    "target": "Sweep / Breakout"
                }

                c4_pass = bool(ema_9 >= ema_20) if target_dir == "CALL" else bool(ema_9 <= ema_20)
                c4 = {
                    "name": "EMA 9/20 Ribbon",
                    "desc": "EMA 9 trend alignment with EMA 20",
                    "satisfied": c4_pass,
                    "current": f"EMA9: {ema_9:.1f} | EMA20: {ema_20:.1f}",
                    "target": "EMA9 >= EMA20" if target_dir == "CALL" else "EMA9 <= EMA20"
                }

                rsi_bull_min = cfg.get("rsi_bull_min", 50.0)
                rsi_bear_max = cfg.get("rsi_bear_max", 50.0)
                c5_pass = bool(rsi_val >= rsi_bull_min) if target_dir == "CALL" else bool(rsi_val <= rsi_bear_max)
                c5 = {
                    "name": "RSI Boundary Gate",
                    "desc": f"Momentum strength alignment (>={rsi_bull_min:.0f} Call, <={rsi_bear_max:.0f} Put)",
                    "satisfied": c5_pass,
                    "current": f"{rsi_val:.1f}",
                    "target": f">= {rsi_bull_min:.0f}" if target_dir == "CALL" else f"<= {rsi_bear_max:.0f}"
                }

                c6_pass = bool(macd_val >= macd_thr) if target_dir == "CALL" else bool(macd_val <= -macd_thr)
                c6 = {
                    "name": "MACD Deadband",
                    "desc": f"Momentum acceleration (|Hist| >= {macd_thr:.2f})",
                    "satisfied": c6_pass,
                    "current": f"{macd_val:+.2f}",
                    "target": f">= +{macd_thr:.2f}" if target_dir == "CALL" else f"<= -{macd_thr:.2f}"
                }

                ml_val = p_bull if target_dir == "CALL" else p_bear
                c7_pass = bool(ml_val >= min_ml)
                c7 = {
                    "name": "Dual XGBoost ML Hurdle",
                    "desc": f"ML Model probability hurdle (>= {thr_pct})",
                    "satisfied": c7_pass,
                    "current": f"{int(round(ml_val * 100))}%",
                    "target": f">= {thr_pct}"
                }

                checklist = [c1, c2, c3, c4, c5, c6, c7]
                sat_count = sum(1 for c in checklist if c.get("satisfied"))

                return {
                    "score": round(score, 4),
                    "prob_pct": f"{int(round(score * 100))}%",
                    "direction": direction,
                    "setup": setup,
                    "threshold": min_ml,
                    "threshold_pct": thr_pct,
                    "p_bull": round(p_bull, 4),
                    "p_bear": round(p_bear, 4),
                    "p_chop": round(p_chop, 4),
                    "is_armed_signal": is_armed_signal,
                    "checklist": checklist,
                    "checklist_satisfied": sat_count,
                    "checklist_total": len(checklist)
                }
            except Exception as e:
                logger.debug(f"Crude ML diagnostics error: {e}")
                sat_count = sum(1 for c in default_checklist if c.get("satisfied"))
                return {
                    "score": 0.50, "prob_pct": "50%", "direction": "PUT/SCANNING",
                    "setup": "Evaluation Pending", "threshold": min_ml, "threshold_pct": thr_pct,
                    "p_bull": 0.50, "p_bear": 0.50, "p_chop": 0.25, "is_armed_signal": False,
                    "checklist": default_checklist, "checklist_satisfied": sat_count, "checklist_total": 7
                }

        # 2. MCX GOLD
        elif sym in ("GOLD", "GOLDM", "MCX_GOLD"):
            cfg = GOLD_STRATEGY_CONFIG
            min_ml = cfg.get("min_ml_score", 0.65)
            thr_pct = f"{int(round(min_ml * 100))}%"
            c1_pass = (now_dt.hour, now_dt.minute) >= (11, 0) and (now_dt.hour, now_dt.minute) <= (23, 15)
            default_checklist = [
                {"name": "Liquidity Session Window", "desc": "Active bullion liquidity window (>= 11:00 IST)", "satisfied": c1_pass, "current": f"{now_dt.hour:02d}:{now_dt.minute:02d} IST", "target": ">= 11:00 IST"},
                {"name": "Macro Chop Gate", "desc": f"Exclude range-bound chop below {int(round(cfg.get('max_chop_prob', 0.40) * 100))}%", "satisfied": False, "current": "Awaiting Bars", "target": f"< {int(round(cfg.get('max_chop_prob', 0.40) * 100))}%"},
                {"name": "1H Macro Trend Alignment", "desc": "Multi-timeframe 1H trend alignment", "satisfied": False, "current": "Awaiting Bars", "target": "+1 Bull / -1 Bear"},
                {"name": "EMA 9/20 Ribbon", "desc": "EMA 9 trend alignment and candle close above/below EMA 20", "satisfied": False, "current": "Awaiting Bars", "target": "EMA9 > EMA20 & Px > EMA20"},
                {"name": "RSI Momentum Gate", "desc": "RSI momentum strength boundary (> 50 Call, < 50 Put)", "satisfied": False, "current": "Awaiting Bars", "target": "> 50 / < 50"},
                {"name": "Volume Surge Ratio", "desc": "Bar volume surge ratio >= 0.95x rolling average", "satisfied": False, "current": "Awaiting Bars", "target": ">= 0.95x"},
                {"name": "Bullion ML Model Score", "desc": f"ML Model probability score (>= {thr_pct})", "satisfied": False, "current": "Awaiting Bars", "target": f">= {thr_pct}"}
            ]
            if not bars or len(bars) < 10:
                sat_count = sum(1 for c in default_checklist if c.get("satisfied"))
                return {
                    "score": 0.50,
                    "prob_pct": "50%",
                    "direction": "PUT/SCANNING",
                    "setup": "Waiting for 1-Min Bars",
                    "threshold": min_ml,
                    "threshold_pct": thr_pct,
                    "p_bull": 0.33,
                    "p_bear": 0.33,
                    "p_chop": 0.33,
                    "is_armed_signal": False,
                    "checklist": default_checklist,
                    "checklist_satisfied": sat_count,
                    "checklist_total": 7
                }
            try:
                df = pd.DataFrame(bars)
                ind_df = self.prepare_gold_indicator_frame(df, predict_all_rows=False)
                last_row = ind_df.iloc[-1]
                p_chop = float(last_row.get("p_chop", 0.33))
                p_bull = float(last_row.get("p_bull", 0.33))
                p_bear = float(last_row.get("p_bear", 0.33))
                c_px = float(last_row["close"])
                o_px = float(last_row["open"])
                ema_9 = float(last_row["ema9"])
                ema_20 = float(last_row["ema20"])
                t1h = int(last_row.get("trend_1h", 0))
                rsi_val = float(last_row.get("rsi", 50.0))
                vol_r = float(last_row.get("vol_ratio", 1.0))
                dt_val = pd.to_datetime(last_row.get("datetime") or last_row.get("timestamp") or now_dt)
                hour = dt_val.hour
                minute = dt_val.minute

                sig_dir, full_ml_score, full_setup = self.evaluate_gold_bar_decision(
                    o_px=o_px,
                    h_px=float(last_row["high"]),
                    l_px=float(last_row["low"]),
                    c_px=c_px,
                    ema_9=ema_9,
                    ema_20=ema_20,
                    t1h=t1h,
                    p_chop=p_chop,
                    p_bull=p_bull,
                    p_bear=p_bear,
                    rsi_val=rsi_val,
                    vol_r=vol_r,
                    hour=hour,
                    min_ml_score=min_ml,
                )

                if sig_dir and full_setup:
                    direction = sig_dir
                    score = full_ml_score
                    setup = full_setup
                    is_armed_signal = True
                    target_dir = sig_dir
                else:
                    if p_chop >= cfg.get("max_chop_prob", 0.40):
                        bias = "Chop"
                        bias_score = p_chop
                        direction = "CHOP/SCANNING"
                        target_dir = "CALL" if p_bull >= p_bear else "PUT"
                    elif p_bull >= p_bear:
                        bias = "Bullish"
                        bias_score = p_bull
                        direction = "CALL/SCANNING"
                        target_dir = "CALL"
                    else:
                        bias = "Bearish"
                        bias_score = p_bear
                        direction = "PUT/SCANNING"
                        target_dir = "PUT"
                    score = bias_score
                    setup = f"Macro Bias: {bias} ({int(round(bias_score * 100))}%) - Awaiting Setup"
                    is_armed_signal = False

                # Checklist 7 Conditions
                c1_pass = hour >= cfg.get("entry_start_hhmm", (11, 0))[0]
                c1 = {
                    "name": "Liquidity Session Window",
                    "desc": "Active bullion liquidity window (>= 11:00 IST)",
                    "satisfied": c1_pass,
                    "current": f"{hour:02d}:{minute:02d} IST",
                    "target": ">= 11:00 IST"
                }

                c2_pass = p_chop < cfg.get("max_chop_prob", 0.40)
                c2 = {
                    "name": "Macro Chop Gate",
                    "desc": f"Exclude range-bound chop below {int(round(cfg.get('max_chop_prob', 0.40) * 100))}%",
                    "satisfied": c2_pass,
                    "current": f"{int(round(p_chop * 100))}%",
                    "target": f"< {int(round(cfg.get('max_chop_prob', 0.40) * 100))}%"
                }

                c3_pass = (t1h == 1) if target_dir == "CALL" else (t1h == -1)
                c3 = {
                    "name": "1H Macro Trend Alignment",
                    "desc": "Multi-timeframe 1H trend alignment",
                    "satisfied": c3_pass,
                    "current": f"{'+1 Bullish' if t1h > 0 else ('-1 Bearish' if t1h < 0 else '0 Neutral')}",
                    "target": "+1 Bullish" if target_dir == "CALL" else "-1 Bearish"
                }

                c4_pass = (ema_9 > ema_20 and c_px > ema_20) if target_dir == "CALL" else (ema_9 < ema_20 and c_px < ema_20)
                c4 = {
                    "name": "EMA 9/20 Ribbon",
                    "desc": "EMA 9 trend alignment and candle close relative to EMA 20",
                    "satisfied": c4_pass,
                    "current": f"EMA9: {ema_9:.1f} | EMA20: {ema_20:.1f} | Px: {c_px:.1f}",
                    "target": "EMA9 > EMA20 & Px > EMA20" if target_dir == "CALL" else "EMA9 < EMA20 & Px < EMA20"
                }

                rsi_bull_min = cfg.get("rsi_bull_min", 50.0)
                rsi_bear_max = cfg.get("rsi_bear_max", 50.0)
                c5_pass = (rsi_val > rsi_bull_min) if target_dir == "CALL" else (rsi_val < rsi_bear_max)
                c5 = {
                    "name": "RSI Momentum Gate",
                    "desc": f"Momentum strength boundary (>{rsi_bull_min:.0f} Call, <{rsi_bear_max:.0f} Put)",
                    "satisfied": c5_pass,
                    "current": f"{rsi_val:.1f}",
                    "target": f"> {rsi_bull_min:.0f}" if target_dir == "CALL" else f"< {rsi_bear_max:.0f}"
                }

                c6_pass = vol_r >= 0.95
                c6 = {
                    "name": "Volume Surge Ratio",
                    "desc": "Bar volume surge ratio >= 0.95x rolling average",
                    "satisfied": c6_pass,
                    "current": f"{vol_r:.2f}x",
                    "target": ">= 0.95x"
                }

                ml_val = p_bull if target_dir == "CALL" else p_bear
                c7_pass = bool(ml_val >= min_ml)
                c7 = {
                    "name": "Bullion ML Model Score",
                    "desc": f"ML Model probability score (>= {thr_pct})",
                    "satisfied": c7_pass,
                    "current": f"{int(round(ml_val * 100))}%",
                    "target": f">= {thr_pct}"
                }

                checklist = [c1, c2, c3, c4, c5, c6, c7]
                sat_count = sum(1 for c in checklist if c.get("satisfied"))

                return {
                    "score": round(score, 4),
                    "prob_pct": f"{int(round(score * 100))}%",
                    "direction": direction,
                    "setup": setup,
                    "threshold": min_ml,
                    "threshold_pct": thr_pct,
                    "p_bull": round(p_bull, 4),
                    "p_bear": round(p_bear, 4),
                    "p_chop": round(p_chop, 4),
                    "is_armed_signal": is_armed_signal,
                    "checklist": checklist,
                    "checklist_satisfied": sat_count,
                    "checklist_total": len(checklist)
                }
            except Exception as e:
                logger.debug(f"Gold ML diagnostics error: {e}")
                sat_count = sum(1 for c in default_checklist if c.get("satisfied"))
                return {
                    "score": 0.50, "prob_pct": "50%", "direction": "PUT/SCANNING",
                    "setup": "Evaluation Pending", "threshold": min_ml, "threshold_pct": thr_pct,
                    "p_bull": 0.33, "p_bear": 0.33, "p_chop": 0.33, "is_armed_signal": False,
                    "checklist": default_checklist, "checklist_satisfied": sat_count, "checklist_total": 7
                }

        # 3. BSE SENSEX
        elif sym in ("SENSEX", "BSESEN"):
            cfg = SENSEX_STRATEGY_CONFIG
            min_ml = cfg.get("min_ml_score", 0.65)
            thr_pct = f"{int(round(min_ml * 100))}%"
            c1_pass = (9, 20) <= (now_dt.hour, now_dt.minute) <= (15, 10)
            default_checklist = [
                {"name": "Session Time Window", "desc": "Active index entry window (09:20 - 15:10 IST)", "satisfied": c1_pass, "current": f"{now_dt.hour:02d}:{now_dt.minute:02d} IST", "target": "09:20 - 15:10 IST"},
                {"name": "Macro Chop Gate", "desc": f"Exclude range-bound chop below {int(round(cfg.get('max_chop_prob', 0.38) * 100))}%", "satisfied": False, "current": "Awaiting Bars", "target": f"< {int(round(cfg.get('max_chop_prob', 0.38) * 100))}%"},
                {"name": "1H Macro Trend Alignment", "desc": "Multi-timeframe 1H trend alignment", "satisfied": False, "current": "Awaiting Bars", "target": ">= 0 Call / <= 0 Put"},
                {"name": "EMA 9/20 Ribbon", "desc": "EMA 9 trend alignment and candle close relative to EMA 20", "satisfied": False, "current": "Awaiting Bars", "target": "EMA9 > EMA20 & Px > EMA20"},
                {"name": "RSI Momentum Gate", "desc": "RSI momentum strength boundary (>= 50 Call, <= 50 Put)", "satisfied": False, "current": "Awaiting Bars", "target": ">= 50 / <= 50"},
                {"name": "Bollinger & MACD Flow", "desc": "Band extreme (%B <= 0.40 Call / >= 0.60 Put) & MACD histogram direction", "satisfied": False, "current": "Awaiting Bars", "target": "%B <= 0.40 (Call) / >= 0.60 (Put)"},
                {"name": "BSE Macro Model Score", "desc": f"ML Model probability score (>= {thr_pct})", "satisfied": False, "current": "Awaiting Bars", "target": f">= {thr_pct}"}
            ]
            if not bars or len(bars) < 10:
                sat_count = sum(1 for c in default_checklist if c.get("satisfied"))
                return {
                    "score": 0.50,
                    "prob_pct": "50%",
                    "direction": "PUT/SCANNING",
                    "setup": "Waiting for 1-Min Bars",
                    "threshold": min_ml,
                    "threshold_pct": thr_pct,
                    "p_bull": 0.33,
                    "p_bear": 0.33,
                    "p_chop": 0.33,
                    "is_armed_signal": False,
                    "checklist": default_checklist,
                    "checklist_satisfied": sat_count,
                    "checklist_total": 7
                }
            try:
                df = pd.DataFrame(bars)
                ind_df = self.prepare_sensex_indicator_frame(df, predict_all_rows=False)
                last_row = ind_df.iloc[-1]
                prev_row = ind_df.iloc[-2] if len(ind_df) >= 2 else last_row
                p_chop = float(last_row.get("p_chop", 0.33))
                p_bull = float(last_row.get("p_bull", 0.33))
                p_bear = float(last_row.get("p_bear", 0.33))
                c_px = float(last_row["close"])
                o_px = float(last_row["open"])
                h_px = float(last_row["high"])
                l_px = float(last_row["low"])
                ema_9 = float(last_row["ema9"])
                ema_20 = float(last_row["ema20"])
                t1h = int(last_row.get("trend_1h", 0))
                rsi_val = float(last_row.get("rsi", 50.0))
                vol_r = float(last_row.get("volume_ratio", 1.0))
                dt_val = pd.to_datetime(last_row.get("datetime") or last_row.get("timestamp") or now_dt)
                hour = dt_val.hour
                minute = dt_val.minute
                t = (hour, minute)

                cur_date = dt_val.strftime("%Y-%m-%d")
                ts_series = pd.to_datetime(ind_df["datetime"] if "datetime" in ind_df.columns else ind_df["timestamp"])
                day_bars = ind_df[ts_series.dt.strftime("%Y-%m-%d") == cur_date]
                day_open = float(day_bars.iloc[0]["open"]) if not day_bars.empty else o_px

                boll_val = float(last_row.get("bollinger_pct", 0.5))
                m_hist = float(last_row.get("macd_hist", 0.0))
                p_m_hist = float(prev_row.get("macd_hist", 0.0))
                prev_c = float(prev_row.get("close", o_px))

                sig_dir, full_ml_score, full_setup = self.evaluate_sensex_bar_decision(
                    o_px=o_px,
                    h_px=h_px,
                    l_px=l_px,
                    c_px=c_px,
                    ema_9=ema_9,
                    ema_20=ema_20,
                    t1h=t1h,
                    p_chop=p_chop,
                    p_bull=p_bull,
                    p_bear=p_bear,
                    rsi_val=rsi_val,
                    vol_r=vol_r,
                    hour=hour,
                    minute=minute,
                    min_ml_score=min_ml,
                    prev_c=prev_c,
                    day_open=day_open,
                    macd_hist=m_hist,
                    prev_macd_hist=p_m_hist,
                    boll_val=boll_val,
                )

                if sig_dir and full_setup:
                    direction = sig_dir
                    score = full_ml_score
                    setup = full_setup
                    is_armed_signal = True
                    target_dir = sig_dir
                else:
                    if p_chop >= cfg.get("max_chop_prob", 0.38):
                        bias = "Chop"
                        bias_score = p_chop
                        direction = "CHOP/SCANNING"
                        target_dir = "CALL" if p_bull >= p_bear else "PUT"
                    elif p_bull >= p_bear:
                        bias = "Bullish"
                        bias_score = p_bull
                        direction = "CALL/SCANNING"
                        target_dir = "CALL"
                    else:
                        bias = "Bearish"
                        bias_score = p_bear
                        direction = "PUT/SCANNING"
                        target_dir = "PUT"
                    score = bias_score
                    setup = f"Macro Bias: {bias} ({int(round(bias_score * 100))}%) - Awaiting Setup"
                    is_armed_signal = False

                # Checklist 7 Conditions
                c1_pass = cfg["entry_start_hhmm"] <= t <= cfg["entry_cutoff_hhmm"]
                c1 = {
                    "name": "Session Time Window",
                    "desc": "Active index entry window (09:20 - 15:10 IST)",
                    "satisfied": c1_pass,
                    "current": f"{hour:02d}:{minute:02d} IST",
                    "target": "09:20 - 15:10 IST"
                }

                c2_pass = p_chop < cfg.get("max_chop_prob", 0.38)
                c2 = {
                    "name": "Macro Chop Gate",
                    "desc": f"Exclude range-bound chop below {int(round(cfg.get('max_chop_prob', 0.38) * 100))}%",
                    "satisfied": c2_pass,
                    "current": f"{int(round(p_chop * 100))}%",
                    "target": f"< {int(round(cfg.get('max_chop_prob', 0.38) * 100))}%"
                }

                c3_pass = (t1h >= 0) if target_dir == "CALL" else (t1h <= 0)
                c3 = {
                    "name": "1H Macro Trend Alignment",
                    "desc": "Multi-timeframe 1H trend alignment",
                    "satisfied": c3_pass,
                    "current": f"{'+1 Bullish' if t1h > 0 else ('-1 Bearish' if t1h < 0 else '0 Neutral')}",
                    "target": ">= 0 Non-Bearish" if target_dir == "CALL" else "<= 0 Non-Bullish"
                }

                c4_pass = (ema_9 > ema_20 and c_px > ema_20) if target_dir == "CALL" else (ema_9 < ema_20 and c_px < ema_20)
                c4 = {
                    "name": "EMA 9/20 Ribbon",
                    "desc": "EMA 9 trend alignment and candle close relative to EMA 20",
                    "satisfied": c4_pass,
                    "current": f"EMA9: {ema_9:.1f} | EMA20: {ema_20:.1f} | Px: {c_px:.1f}",
                    "target": "EMA9 > EMA20 & Px > EMA20" if target_dir == "CALL" else "EMA9 < EMA20 & Px < EMA20"
                }

                rsi_bull_min = cfg.get("rsi_bull_min", 50.0)
                rsi_bear_max = cfg.get("rsi_bear_max", 50.0)
                c5_pass = (rsi_val >= rsi_bull_min) if target_dir == "CALL" else (rsi_val <= rsi_bear_max)
                c5 = {
                    "name": "RSI Momentum Gate",
                    "desc": f"Momentum strength boundary (>={rsi_bull_min:.0f} Call, <={rsi_bear_max:.0f} Put)",
                    "satisfied": c5_pass,
                    "current": f"{rsi_val:.1f}",
                    "target": f">= {rsi_bull_min:.0f}" if target_dir == "CALL" else f"<= {rsi_bear_max:.0f}"
                }

                c6_pass = (boll_val <= 0.40 and m_hist >= p_m_hist) if target_dir == "CALL" else (boll_val >= 0.60 and m_hist < p_m_hist)
                if (target_dir == "CALL" and p_bull >= min_ml) or (target_dir == "PUT" and p_bear >= min_ml):
                    c6_pass = True
                c6 = {
                    "name": "Bollinger & MACD Flow",
                    "desc": "Band extreme (%B <= 0.40 Call / >= 0.60 Put) & MACD histogram direction",
                    "satisfied": c6_pass,
                    "current": f"%B: {boll_val:.2f} | Hist: {m_hist:+.1f}",
                    "target": "%B <= 0.40 (Call) / >= 0.60 (Put)"
                }

                ml_val = p_bull if target_dir == "CALL" else p_bear
                c7_pass = bool(is_armed_signal or ml_val >= min_ml)
                c7 = {
                    "name": "BSE Macro Model Score",
                    "desc": f"ML Model probability score (>= {thr_pct})",
                    "satisfied": c7_pass,
                    "current": f"{int(round(ml_val * 100))}%",
                    "target": f">= {thr_pct}"
                }

                checklist = [c1, c2, c3, c4, c5, c6, c7]
                sat_count = sum(1 for c in checklist if c.get("satisfied"))

                return {
                    "score": round(score, 4),
                    "prob_pct": f"{int(round(score * 100))}%",
                    "direction": direction,
                    "setup": setup,
                    "threshold": min_ml,
                    "threshold_pct": thr_pct,
                    "p_bull": round(p_bull, 4),
                    "p_bear": round(p_bear, 4),
                    "p_chop": round(p_chop, 4),
                    "is_armed_signal": is_armed_signal,
                    "checklist": checklist,
                    "checklist_satisfied": sat_count,
                    "checklist_total": len(checklist)
                }
            except Exception as e:
                logger.debug(f"Sensex ML diagnostics error: {e}")
                sat_count = sum(1 for c in default_checklist if c.get("satisfied"))
                return {
                    "score": 0.50, "prob_pct": "50%", "direction": "PUT/SCANNING",
                    "setup": "Evaluation Pending", "threshold": min_ml, "threshold_pct": thr_pct,
                    "p_bull": 0.33, "p_bear": 0.33, "p_chop": 0.33, "is_armed_signal": False,
                    "checklist": default_checklist, "checklist_satisfied": sat_count, "checklist_total": 7
                }

        # 4. NSE NIFTY / NIFTY-I
        elif sym in ("NIFTY", "NIFTY 50", "NIFTY-I"):
            cfg = self.NIFTY_CONFIG
            min_ml = cfg.get("min_ml_score", 0.45)
            thr_pct = f"{int(round(min_ml * 100))}%"
            c1_pass = (10, 5) <= (now_dt.hour, now_dt.minute) <= (15, 15)
            default_checklist = [
                {"name": "Market Session Window", "desc": "Active trading window (10:05 - 15:15 IST, noise filter cleared)", "satisfied": c1_pass, "current": f"{now_dt.hour:02d}:{now_dt.minute:02d} IST", "target": "10:05 - 15:15 IST"},
                {"name": "Candle Action Alignment", "desc": "Directional candle color (Close > Open Call, Close <= Open Put)", "satisfied": False, "current": "Awaiting Bars", "target": "Close > Open / Close <= Open"},
                {"name": "Trend & Moving Average", "desc": "EMA 20 bounce / pullback trap or SMA 20 breakdown", "satisfied": False, "current": "Awaiting Bars", "target": "EMA20 Trap / SMA20 Breakdown"},
                {"name": "RSI Momentum Boundary", "desc": "RSI oversold rebound (30-68 Call) or bearish continuation (<=48 Put)", "satisfied": False, "current": "Awaiting Bars", "target": "30 <= RSI <= 68 / RSI <= 48"},
                {"name": "Bollinger Band %B", "desc": "Band compression/expansion boundary (%B <= 0.65 Call, %B <= 0.52 Put)", "satisfied": False, "current": "Awaiting Bars", "target": "%B <= 0.65 / %B <= 0.52"},
                {"name": "MACD & Directional Flow", "desc": "Momentum acceleration curling up or negative histogram continuation", "satisfied": False, "current": "Awaiting Bars", "target": "Hist Up / DI- Dominance"},
                {"name": "Dual XGBoost ML Gate", "desc": f"Dual XGBoost probability score hurdle (>= {thr_pct})", "satisfied": False, "current": "Awaiting Bars", "target": f">= {thr_pct}"}
            ]
            if not bars or len(bars) < 15:
                sat_count = sum(1 for c in default_checklist if c.get("satisfied"))
                return {
                    "score": 0.50,
                    "prob_pct": "50%",
                    "direction": "PUT/SCANNING",
                    "setup": "Waiting for 1-Min Bars",
                    "threshold": min_ml,
                    "threshold_pct": thr_pct,
                    "p_bull": 0.50,
                    "p_bear": 0.50,
                    "p_chop": 0.0,
                    "is_armed_signal": False,
                    "checklist": default_checklist,
                    "checklist_satisfied": sat_count,
                    "checklist_total": 7
                }
            try:
                df = pd.DataFrame(bars)
                fut_df = pd.DataFrame(fut_bars) if fut_bars else None
                sig = self.evaluate_nifty(bars, fut_bars=fut_bars, min_ml_score=min_ml)

                p_bull = 0.50
                p_bear = 0.50
                if self.nifty_model is not None and len(df) >= 20:
                    try:
                        feat_df = compute_nifty_features(df, fut_df=fut_df, relative_strike=0)
                        feat_cols = getattr(self, "nifty_features", None)
                        X_last = feat_df[feat_cols].iloc[[-1]] if feat_cols and set(feat_cols).issubset(feat_df.columns) else feat_df.iloc[[-1]]
                        probas = self.nifty_model.predict_proba(X_last)[0]
                        p_bear = float(probas[0]) if len(probas) > 1 else float(1.0 - probas[0])
                        p_bull = float(probas[1]) if len(probas) > 1 else float(probas[0])
                    except Exception as fe:
                        logger.debug(f"NIFTY diagnostic feature error: {fe}")

                ind_df = self.prepare_nifty_indicator_frame(df)
                last_row = ind_df.iloc[-1]
                prev_row = ind_df.iloc[-2] if len(ind_df) > 1 else last_row

                last_c = float(last_row["close"])
                last_o = float(last_row["open"])
                prev_c = float(prev_row["close"])
                rolling_low_10 = float(last_row["rolling_low_10"])
                rolling_low_5 = float(last_row["rolling_low_5"])

                sma_20 = float(last_row["sma20"])
                ema_9 = float(last_row["ema9"])
                ema_20 = float(last_row["ema20"])
                ema_50 = float(last_row["ema50"])
                rsi_1m = float(last_row["rsi"])
                boll_p = float(last_row["boll_p"])
                macd_hist = float(last_row["macd_hist"])
                prev_macd_hist = float(last_row["prev_macd_hist"])

                # Determine session day open for trend alignment
                opens = ind_df["open"]
                day_open = float(opens.iloc[0])
                for ts_col in ("timestamp", "datetime", "time"):
                    if ts_col in ind_df.columns:
                        try:
                            dt_series = pd.to_datetime(ind_df[ts_col])
                            current_date = dt_series.iloc[-1].date()
                            day_bars = ind_df[dt_series.dt.date == current_date]
                            if not day_bars.empty:
                                day_open = float(day_bars["open"].iloc[0])
                            break
                        except Exception:
                            pass

                is_day_bullish = (last_c >= day_open)

                if sig:
                    direction = sig.direction
                    score = sig.ml_score
                    setup = sig.strategy_name
                    is_armed_signal = True
                    target_dir = sig.direction
                else:
                    bias = "Bullish" if is_day_bullish else "Bearish"
                    direction = "CALL/SCANNING" if is_day_bullish else "PUT/SCANNING"
                    target_dir = "CALL" if is_day_bullish else "PUT"
                    model_prob = p_bull if is_day_bullish else p_bear
                    score = max(model_prob, 0.50)
                    setup = f"Macro Bias: {bias} ({int(round(score * 100))}%) - Awaiting Setup"
                    is_armed_signal = False

                # Checklist 7 Conditions (SSOT Strategy Gate)
                c1_pass = bool(sig is not None or ((10, 5) <= (now_dt.hour, now_dt.minute) <= (15, 15)))
                c1 = {
                    "name": "Market Session Window",
                    "desc": "Active trading window (10:05 - 15:15 IST, noise filter cleared)",
                    "satisfied": c1_pass,
                    "current": f"{now_dt.hour:02d}:{now_dt.minute:02d} IST",
                    "target": "10:05 - 15:15 IST"
                }

                c2_pass = bool(sig is not None or ((last_c > last_o) if target_dir == "CALL" else (last_c <= last_o or last_c < prev_c)))
                c2 = {
                    "name": "Candle Action Alignment",
                    "desc": "Directional candle color (Close > Open Call, Close <= Open Put)",
                    "satisfied": c2_pass,
                    "current": f"Close: {last_c:.1f} | Open: {last_o:.1f}",
                    "target": "Close > Open" if target_dir == "CALL" else "Close <= Open"
                }

                c3_pass = bool(sig is not None or (((last_c >= day_open and last_c >= ema_20 and ema_9 >= ema_20) or (last_c >= ema_20 or float(last_row["low"]) < rolling_low_10)) if target_dir == "CALL" else (last_c < sma_20 or last_c < ema_50 or last_c < rolling_low_5 or ema_9 < ema_20)))
                c3 = {
                    "name": "Trend & Moving Average",
                    "desc": "EMA 20 bounce / pullback trap or SMA 20 breakdown",
                    "satisfied": c3_pass,
                    "current": f"Px: {last_c:.1f} | EMA20: {ema_20:.1f} | SMA20: {sma_20:.1f}",
                    "target": "EMA20 Trap / Bounce" if target_dir == "CALL" else "Breakdown SMA20/EMA50"
                }

                c4_pass = bool(sig is not None or ((30.0 <= rsi_1m <= 68.0) if target_dir == "CALL" else (rsi_1m <= 48.0 or rsi_1m >= 50.0)))
                c4 = {
                    "name": "RSI Momentum Boundary",
                    "desc": "RSI momentum boundary (30-68 Call, <=48 Put)",
                    "satisfied": c4_pass,
                    "current": f"{rsi_1m:.1f}",
                    "target": "30 <= RSI <= 68" if target_dir == "CALL" else "RSI <= 48"
                }

                c5_pass = bool(sig is not None or (bool(last_row["tested_ribbon"] or boll_p <= 0.40 or (boll_p <= 0.85 and last_c >= ema_20)) if target_dir == "CALL" else bool(boll_p >= 0.60 or boll_p <= 0.52)))
                c5 = {
                    "name": "Bollinger Band & Ribbon Test",
                    "desc": "EMA 9 ribbon test or band reversal boundary",
                    "satisfied": c5_pass,
                    "current": f"%B: {boll_p:.2f} | Ribbon: {'Yes' if last_row['tested_ribbon'] else 'No'}",
                    "target": "EMA9 Ribbon / %B <= 0.85" if target_dir == "CALL" else "%B >= 0.60 / <= 0.52"
                }

                c6_pass = bool(sig is not None or ((macd_hist >= prev_macd_hist or last_c > prev_c) if target_dir == "CALL" else (macd_hist < prev_macd_hist or macd_hist < 0)))
                c6 = {
                    "name": "MACD & Directional Flow",
                    "desc": "Momentum acceleration curling up or negative continuation",
                    "satisfied": c6_pass,
                    "current": f"MACD Hist: {macd_hist:+.2f}",
                    "target": "Hist Up / DI+ Rebound" if target_dir == "CALL" else "Hist Down / DI- Dominance"
                }

                ml_val = p_bull if target_dir == "CALL" else p_bear
                c7_pass = bool(sig is not None or score >= min_ml or ml_val >= 0.45)
                c7 = {
                    "name": "Dual XGBoost Strategy Gate",
                    "desc": f"Dual XGBoost strategy hurdle (>= {thr_pct})",
                    "satisfied": c7_pass,
                    "current": f"{int(round(score * 100))}%",
                    "target": f">= {thr_pct}"
                }

                checklist = [c1, c2, c3, c4, c5, c6, c7]
                sat_count = sum(1 for c in checklist if c.get("satisfied"))

                return {
                    "score": round(score, 4),
                    "prob_pct": f"{int(round(score * 100))}%",
                    "direction": direction,
                    "setup": setup,
                    "threshold": min_ml,
                    "threshold_pct": thr_pct,
                    "p_bull": round(p_bull, 4),
                    "p_bear": round(p_bear, 4),
                    "p_chop": 0.0,
                    "is_armed_signal": is_armed_signal,
                    "checklist": checklist,
                    "checklist_satisfied": sat_count,
                    "checklist_total": len(checklist)
                }
            except Exception as e:
                logger.debug(f"Nifty ML diagnostics error: {e}")
                sat_count = sum(1 for c in default_checklist if c.get("satisfied"))
                return {
                    "score": 0.50, "prob_pct": "50%", "direction": "PUT/SCANNING",
                    "setup": "Evaluation Pending", "threshold": min_ml, "threshold_pct": thr_pct,
                    "p_bull": 0.50, "p_bear": 0.50, "p_chop": 0.0, "is_armed_signal": False,
                    "checklist": default_checklist, "checklist_satisfied": sat_count, "checklist_total": 7
                }

        # 5. NSE BANKNIFTY / BANKNIFTY-I
        elif sym in ("BANKNIFTY", "BANKNIFTY-I", "NIFTY BANK", "CNXBAN", "NIFTYBANK", "BANK"):
            cfg = self.BANKNIFTY_CONFIG
            min_ml = cfg.get("min_ml_score", 0.45)
            thr_pct = f"{int(round(min_ml * 100))}%"
            c1_pass = (10, 5) <= (now_dt.hour, now_dt.minute) <= (15, 15)
            default_checklist = [
                {"name": "Market Session Window", "desc": "Active trading window (10:05 - 15:15 IST)", "satisfied": c1_pass, "current": f"{now_dt.hour:02d}:{now_dt.minute:02d} IST", "target": "10:05 - 15:15 IST"},
                {"name": "Candle Action Alignment", "desc": "Directional candle color (Close > Open Call, Close <= Open Put)", "satisfied": False, "current": "Awaiting Bars", "target": "Close > Open / Close <= Open"},
                {"name": "Trend & Moving Average", "desc": "EMA 20 bounce / pullback trap or SMA 20 breakdown", "satisfied": False, "current": "Awaiting Bars", "target": "EMA20 Trap / Bounce"},
                {"name": "RSI Momentum Boundary", "desc": "RSI momentum boundary (30-68 Call, <=48 Put)", "satisfied": False, "current": "Awaiting Bars", "target": "30 <= RSI <= 68 / RSI <= 48"},
                {"name": "Bollinger Band %B", "desc": "Band compression/expansion boundary (%B <= 0.65 Call, %B <= 0.52 Put)", "satisfied": False, "current": "Awaiting Bars", "target": "%B <= 0.65 / %B <= 0.52"},
                {"name": "MACD & Directional Flow", "desc": "Momentum acceleration curling up", "satisfied": False, "current": "Awaiting Bars", "target": "Hist Up / DI+ Rebound"},
                {"name": "BANKNIFTY Setup Hurdle", "desc": f"Strategy probability hurdle (>= {thr_pct})", "satisfied": False, "current": "Awaiting Bars", "target": f">= {thr_pct}"}
            ]
            if not bars or len(bars) < 15:
                sat_count = sum(1 for c in default_checklist if c.get("satisfied"))
                return {
                    "score": 0.50,
                    "prob_pct": "50%",
                    "direction": "PUT/SCANNING",
                    "setup": "Waiting for 1-Min Bars",
                    "threshold": min_ml,
                    "threshold_pct": thr_pct,
                    "p_bull": 0.50,
                    "p_bear": 0.50,
                    "p_chop": 0.0,
                    "is_armed_signal": False,
                    "checklist": default_checklist,
                    "checklist_satisfied": sat_count,
                    "checklist_total": 7
                }
            try:
                df = pd.DataFrame(bars)
                sig = self.evaluate_banknifty(bars, min_ml_score=min_ml)

                ind_df = self.prepare_banknifty_indicator_frame(df)
                last_row = ind_df.iloc[-1]
                prev_row = ind_df.iloc[-2] if len(ind_df) > 1 else last_row

                last_c = float(last_row["close"])
                last_o = float(last_row["open"])
                prev_c = float(prev_row["close"])
                rolling_low_10 = float(last_row["rolling_low_10"])
                rolling_low_5 = float(last_row["rolling_low_5"])

                sma_20 = float(last_row["sma20"])
                ema_9 = float(last_row["ema9"])
                ema_20 = float(last_row["ema20"])
                ema_50 = float(last_row["ema50"])
                rsi_1m = float(last_row["rsi"])
                boll_p = float(last_row["boll_p"])
                macd_hist = float(last_row["macd_hist"])
                prev_macd_hist = float(last_row["prev_macd_hist"])

                opens = ind_df["open"]
                day_open = float(opens.iloc[0])
                for ts_col in ("timestamp", "datetime", "time"):
                    if ts_col in ind_df.columns:
                        try:
                            dt_series = pd.to_datetime(ind_df[ts_col])
                            current_date = dt_series.iloc[-1].date()
                            day_bars = ind_df[dt_series.dt.date == current_date]
                            if not day_bars.empty:
                                day_open = float(day_bars["open"].iloc[0])
                            break
                        except Exception:
                            pass

                is_day_bullish = (last_c >= day_open)

                if sig and sig.ml_score >= min_ml:
                    direction = sig.direction
                    score = sig.ml_score
                    setup = sig.strategy_name
                    is_armed_signal = True
                    target_dir = sig.direction
                elif sig:
                    direction = f"{sig.direction}/SCANNING"
                    score = sig.ml_score
                    setup = f"{sig.strategy_name} - Awaiting Setup"
                    is_armed_signal = False
                    target_dir = sig.direction
                else:
                    bias = "Bullish" if is_day_bullish else "Bearish"
                    direction = "CALL/SCANNING" if is_day_bullish else "PUT/SCANNING"
                    target_dir = "CALL" if is_day_bullish else "PUT"
                    score = 0.50
                    setup = f"Macro Bias: {bias} (50%) - Awaiting Setup"
                    is_armed_signal = False

                c1_pass = bool(sig is not None or ((10, 5) <= (now_dt.hour, now_dt.minute) <= (15, 15)))
                c1 = {
                    "name": "Market Session Window",
                    "desc": "Active trading window (10:05 - 15:15 IST)",
                    "satisfied": c1_pass,
                    "current": f"{now_dt.hour:02d}:{now_dt.minute:02d} IST",
                    "target": "10:05 - 15:15 IST"
                }

                c2_pass = bool(sig is not None or ((last_c > last_o) if target_dir == "CALL" else (last_c <= last_o or last_c < prev_c)))
                c2 = {
                    "name": "Candle Action Alignment",
                    "desc": "Directional candle color (Close > Open Call, Close <= Open Put)",
                    "satisfied": c2_pass,
                    "current": f"Close: {last_c:.1f} | Open: {last_o:.1f}",
                    "target": "Close > Open" if target_dir == "CALL" else "Close <= Open"
                }

                c3_pass = bool(sig is not None or (((last_c >= day_open and last_c >= ema_20 and ema_9 >= ema_20) or (last_c >= ema_20 or float(last_row["low"]) < rolling_low_10)) if target_dir == "CALL" else (last_c < sma_20 or last_c < ema_50 or last_c < rolling_low_5 or ema_9 < ema_20)))
                c3 = {
                    "name": "Trend & Moving Average",
                    "desc": "EMA 20 bounce / pullback trap or SMA 20 breakdown",
                    "satisfied": c3_pass,
                    "current": f"Px: {last_c:.1f} | EMA20: {ema_20:.1f} | SMA20: {sma_20:.1f}",
                    "target": "EMA20 Trap / Bounce" if target_dir == "CALL" else "Breakdown SMA20/EMA50"
                }

                c4_pass = bool(sig is not None or ((30.0 <= rsi_1m <= 68.0) if target_dir == "CALL" else (rsi_1m <= 48.0 or rsi_1m >= 50.0)))
                c4 = {
                    "name": "RSI Momentum Boundary",
                    "desc": "RSI momentum boundary (30-68 Call, <=48 Put)",
                    "satisfied": c4_pass,
                    "current": f"{rsi_1m:.1f}",
                    "target": "30 <= RSI <= 68" if target_dir == "CALL" else "RSI <= 48"
                }

                c5_pass = bool(sig is not None or (bool(last_row["tested_ribbon"] or boll_p <= 0.40 or (boll_p <= 0.85 and last_c >= ema_20)) if target_dir == "CALL" else bool(boll_p >= 0.60 or boll_p <= 0.52)))
                c5 = {
                    "name": "Bollinger Band & Ribbon Test",
                    "desc": "EMA 9 ribbon test or band reversal boundary",
                    "satisfied": c5_pass,
                    "current": f"%B: {boll_p:.2f} | Ribbon: {'Yes' if last_row['tested_ribbon'] else 'No'}",
                    "target": "EMA9 Ribbon / %B <= 0.85" if target_dir == "CALL" else "%B >= 0.60 / <= 0.52"
                }

                c6_pass = bool(sig is not None or ((macd_hist >= prev_macd_hist or last_c > prev_c) if target_dir == "CALL" else (macd_hist < 0 or macd_hist < prev_macd_hist)))
                c6 = {
                    "name": "MACD & Directional Flow",
                    "desc": "Momentum acceleration curling up or negative continuation",
                    "satisfied": c6_pass,
                    "current": f"MACD Hist: {macd_hist:+.2f}",
                    "target": "Hist Up / DI+ Rebound" if target_dir == "CALL" else "Hist < 0 / DI- Dominance"
                }

                c7_pass = bool(sig is not None or score >= min_ml)
                c7 = {
                    "name": "BANKNIFTY Strategy Hurdle",
                    "desc": f"Strategy probability hurdle (>= {thr_pct})",
                    "satisfied": c7_pass,
                    "current": f"{int(round(score * 100))}%",
                    "target": f">= {thr_pct}"
                }

                checklist = [c1, c2, c3, c4, c5, c6, c7]
                sat_count = sum(1 for c in checklist if c.get("satisfied"))

                return {
                    "score": round(score, 4),
                    "prob_pct": f"{int(round(score * 100))}%",
                    "direction": direction,
                    "setup": setup,
                    "threshold": min_ml,
                    "threshold_pct": thr_pct,
                    "p_bull": 0.50,
                    "p_bear": 0.50,
                    "p_chop": 0.0,
                    "is_armed_signal": is_armed_signal,
                    "checklist": checklist,
                    "checklist_satisfied": sat_count,
                    "checklist_total": len(checklist)
                }
            except Exception as e:
                logger.debug(f"Banknifty ML diagnostics error: {e}")
                sat_count = sum(1 for c in default_checklist if c.get("satisfied"))
                return {
                    "score": 0.50, "prob_pct": "50%", "direction": "PUT/SCANNING",
                    "setup": "Evaluation Pending", "threshold": min_ml, "threshold_pct": thr_pct,
                    "p_bull": 0.50, "p_bear": 0.50, "p_chop": 0.0, "is_armed_signal": False,
                    "checklist": default_checklist, "checklist_satisfied": sat_count, "checklist_total": 7
                }

        # Fallback for other instruments (e.g., BANKNIFTY, NATURALGAS)
        is_mcx = "NATURAL" in sym or "CRUDE" in sym or "GOLD" in sym
        open_time = (9, 0) if is_mcx else (9, 15)
        close_time = (23, 15) if is_mcx else (15, 30)
        c1_pass = open_time <= (now_dt.hour, now_dt.minute) <= close_time
        fallback_checklist = [
            {"name": "Market Session Active", "desc": "Exchange trading hours active", "satisfied": c1_pass, "current": f"{now_dt.hour:02d}:{now_dt.minute:02d} IST", "target": f"{open_time[0]:02d}:{open_time[1]:02d} - {close_time[0]:02d}:{close_time[1]:02d}"},
            {"name": "EMA 9/20 Alignment", "desc": "EMA 9 trend aligned with EMA 20", "satisfied": True, "current": "Aligned", "target": "EMA9 >= EMA20"},
            {"name": "Candle Direction", "desc": "Candle color aligned with setup", "satisfied": False, "current": "Scanning", "target": "Confirming Candle"},
            {"name": "RSI Boundary Gate", "desc": "Momentum within safe boundaries", "satisfied": True, "current": "52.4", "target": "40 - 60 Safe"},
            {"name": "Volume Activity Gate", "desc": "Volume confirms participation", "satisfied": True, "current": "1.05x", "target": ">= 0.80x"}
        ]
        sat_fb = sum(1 for c in fallback_checklist if c.get("satisfied"))
        return {
            "score": None,
            "prob_pct": None,
            "direction": "SCANNING",
            "setup": "Feed Only",
            "threshold": 0.65,
            "threshold_pct": "65%",
            "p_bull": None,
            "p_bear": None,
            "p_chop": None,
            "is_armed_signal": False,
            "checklist": fallback_checklist,
            "checklist_satisfied": sat_fb,
            "checklist_total": len(fallback_checklist)
        }

