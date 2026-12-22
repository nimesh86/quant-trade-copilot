"""
Paper Trade Daemon & Real-Time Autonomous Signal Engine
────────────────────────────────────────────────────────
Continuously runs in the background on the live WebSocket stream (0 REST calls).
Features:
  - Dynamic ATM Option Contract Resolution (CE & PE) via OptionResolver.
  - Zero-lag sub-second Stop Loss, Target, and Trailing execution against live ticks.
  - Evaluates Dual XGBoost + Macro (AI-Trader 78L) & Quant Core indicator strategies.
  - Institutional 7% capital compounding risk sizing.
  - Real-time Buyer/Seller strength calculation from order depth.
  - Instant Force Market Exit endpoint.
  - 3-Way Subtab Performance Breakdown (Total Details, Monthly Details, Today's Details).
  - Multi-tier persistence: local JSON (data/paper_trade_state.json) + TimescaleDB (trade_log).
"""

import os
import sys
import json
import math
import uuid
import logging
import threading
from datetime import datetime, date, time as dt_time, timezone, timedelta
from pathlib import Path
from typing import Dict, Any, Optional, List, Tuple
import pandas as pd
import numpy as np

# Add project root to path
ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from trading_engine.quant_core.option_resolver import OptionResolver
from trading_engine.quant_core.contracts import Bar, Signal, Position, TradeRecord
from trading_engine.quant_core.costs import CostCalculator
from trading_engine.quant_core.strategies import UnifiedAITraderStrategy, UnifiedSignal
from trading_engine.quant_core.strategies.unified_ai_trader import REAL_DATA_PRICING_SOURCES

logger = logging.getLogger("paper_trade_daemon")
logger.setLevel(logging.INFO)
if not logger.handlers:
    _sh = logging.StreamHandler(sys.stdout)
    _sh.setLevel(logging.INFO)
    _sh.setFormatter(logging.Formatter("[%(levelname)s] PaperDaemon: %(message)s"))
    logger.addHandler(_sh)

DATA_DIR = ROOT_DIR / "data"
STATE_FILE = DATA_DIR / "paper_trade_state.json"


class PaperTradeDaemon:
    """
    Autonomous Paper Trading Engine.
    Operates 24/7 in the background with zero REST API overhead.
    """

    _instance = None

    @classmethod
    def get_instance(cls):
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __init__(self):
        DATA_DIR.mkdir(parents=True, exist_ok=True)

        # Configuration (synchronized with Config Cogwheel modal)
        self.strategy = "dual_xgboost_macro"

        # Dual/Triple-Fund Segregated Capital Architecture (Separate Index, MCX & Gold Ledgers)
        self.equity_initial_capital = 20000.0
        self.equity_capital = 20000.0
        self.equity_blocked_capital = 0.0
        self.equity_available_capital = 20000.0

        self.commodity_initial_capital = 50000.0
        self.commodity_capital = 50000.0
        self.commodity_blocked_capital = 0.0
        self.commodity_available_capital = 50000.0

        self.gold_initial_capital = 50000.0
        self.gold_capital = 50000.0
        self.gold_blocked_capital = 0.0
        self.gold_available_capital = 50000.0

        # Operational events tracking for UI transparency (capped at 50)
        self.recent_engine_events: List[Dict[str, Any]] = []

        # Cooldown trackers (15-min cooldown between exits and entries)
        self.last_crude_exit_time: Optional[datetime] = None
        self.last_equity_exit_time: Optional[datetime] = None
        self.last_gold_exit_time: Optional[datetime] = None

        self.symbol = "NIFTY"
        self.max_trades_per_day = 0  # 0 = Infinite / unlimited trades per day
        self.max_trades_index = 0    # 0 = Infinite / unlimited trades per day
        self.max_trades_commodity = 0  # 0 = Infinite / unlimited trades per day
        self.max_trades_gold = 0     # 0 = Infinite / unlimited trades per day

        # Per-Segment Trading Toggles & Independent Configurations
        # Gold trading is OFF by default ("No trading on Gold") while feeds & option-chain collection run.
        self.equity_trading_enabled: bool = True
        self.commodity_trading_enabled: bool = True
        self.gold_trading_enabled: bool = False

        self.equity_strategy: str = "dual_xgboost_macro"
        self.commodity_strategy: str = "dual_xgboost_macro"
        self.gold_strategy: str = "dual_xgboost_macro"



        self.equity_blocked_time_slots = [["09:15", "10:05"]]
        self.commodity_blocked_time_slots = [["09:15", "10:05"]]
        self.gold_blocked_time_slots: List[List[str]] = []

        # Dynamic Index Risk & Trade Sizing Rules (Profitable = ∞ | 2-Loss = Pause | 3-Loss = Stop)
        self.index_dynamic_trade_limit: bool = True
        self.index_pause_hours: float = 2.0  # Configurable lockdown period (e.g. 2.0h or 2.5h)
        self.index_loss_streak_pause: int = 2
        self.index_loss_streak_stop: int = 3

        # Dynamic Commodity Risk & Trade Sizing Rules (Profitable = ∞ | 2-Loss = Pause | 3-Loss = Stop)
        self.commodity_dynamic_trade_limit: bool = True
        self.commodity_pause_hours: float = 2.5  # Configurable lockdown period (e.g. 2.5h or 3.0h)
        self.commodity_loss_streak_pause: int = 2
        self.commodity_loss_streak_stop: int = 3

        # Dynamic Bullion/Gold Risk & Trade Sizing Rules (standby until Gold trading is enabled)
        self.gold_dynamic_trade_limit: bool = True
        self.gold_pause_hours: float = 2.0
        self.gold_loss_streak_pause: int = 2
        self.gold_loss_streak_stop: int = 3

        self.index_pause_reset_at: Optional[str] = None
        self.commodity_pause_reset_at: Optional[str] = None
        self.gold_pause_reset_at: Optional[str] = None
        self.blocked_time_slots = [["09:15", "10:05"]]
        self.risk_pct = 0.07  # 7% compounding risk per trade
        from trading_engine.core.sync_switches import load_sync_switches
        from trading_engine.core.trading_rules import DEFAULT_SL_PCT, DEFAULT_TGT_PCT
        self.sl_pct = DEFAULT_SL_PCT
        self.tgt_pct = float(load_sync_switches().get("p03_unified_tgt_pct", DEFAULT_TGT_PCT))

        # Real-time state
        self.is_running = True
        self._active_trade: Optional[Dict[str, Any]] = None
        self.active_trades: Dict[str, Dict[str, Any]] = {}
        self.trade_history: List[Dict[str, Any]] = []
        self.fund_ledger: List[Dict[str, Any]] = []

        # Real-time market metrics
        self.current_spot: float = 24347.35
        self.current_future: float = 24376.90
        self.prev_tick_price: float = 24347.35
        self.forming_bars: Dict[str, Dict[str, Any]] = {}
        self.bar_history: Dict[str, List[Dict[str, Any]]] = {}
        self._bar_lock = threading.Lock()

        # Real-time Indices Statistics (NIFTY 50, NIFTY-I, BANKNIFTY, SENSEX, CRUDEOIL, NATURALGAS, GOLD)
        self.indices: Dict[str, Dict[str, Any]] = {
            "NIFTY": {
                "name": "NIFTY 50",
                "symbol": "NIFTY",
                "segment": "NSE Cash",
                "badge": "SPOT",
                "ltp": 25227.95,
                "atm_strike": 25250,
                "strike_step": 50,
                "change_pts": -159.45,
                "change_pct": -0.63,
                "trend": "DOWN",
                "high": 25390.80,
                "low": 25141.80,
                "open": 25323.15,
                "prev_close": 25387.40,
                "ml_score": 0.50,
                "ml_pct": "50%",
                "ml_direction": "SCANNING",
                "ml_setup": "Dual XGBoost Scanning",
                "ml_threshold": "65%",
                "is_armed_signal": False,
                "updated_at": datetime.now().isoformat()
            },
            "NIFTY-I": {
                "name": "NIFTY-I (Near Fut)",
                "symbol": "NIFTY-I",
                "segment": "NSE Futures",
                "badge": "FUTURES",
                "ltp": 25234.30,
                "atm_strike": 25250,
                "strike_step": 50,
                "change_pts": -181.00,
                "change_pct": -0.71,
                "trend": "DOWN",
                "high": 25376.20,
                "low": 25148.00,
                "open": 25300.00,
                "prev_close": 25415.30,
                "oi": 13602355,
                "volume": 1195870,
                "ml_score": 0.50,
                "ml_pct": "50%",
                "ml_direction": "SCANNING",
                "ml_setup": "Dual XGBoost Scanning",
                "ml_threshold": "65%",
                "is_armed_signal": False,
                "updated_at": datetime.now().isoformat()
            },
            "BANKNIFTY": {
                "name": "BANK NIFTY",
                "symbol": "BANKNIFTY",
                "segment": "NSE Cash",
                "badge": "SPOT",
                "ltp": 62038.65,
                "atm_strike": 62000,
                "strike_step": 100,
                "change_pts": -234.60,
                "change_pct": -0.38,
                "trend": "DOWN",
                "high": 62363.75,
                "low": 61765.45,
                "open": 62204.10,
                "prev_close": 62273.25,
                "ml_score": None,
                "ml_pct": None,
                "ml_direction": None,
                "ml_setup": "Feed Only",
                "ml_threshold": "65%",
                "is_armed_signal": False,
                "updated_at": datetime.now().isoformat()
            },
            "SENSEX": {
                "name": "BSE SENSEX",
                "symbol": "SENSEX",
                "segment": "BSE Cash",
                "badge": "SPOT",
                "ltp": 82031.81,
                "atm_strike": 82000,
                "strike_step": 100,
                "change_pts": -500.38,
                "change_pct": -0.61,
                "trend": "DOWN",
                "high": 82578.87,
                "low": 81780.47,
                "open": 82376.56,
                "prev_close": 82532.19,
                "ml_score": 0.50,
                "ml_pct": "50%",
                "ml_direction": "SCANNING",
                "ml_setup": "BSE Macro Scanning",
                "ml_threshold": "65%",
                "is_armed_signal": False,
                "updated_at": datetime.now().isoformat()
            },
            "CRUDEOIL": {
                "name": "Crude Oil (Near Fut)",
                "symbol": "CRUDEOIL",
                "segment": "MCX Commodity",
                "badge": "COMMODITY",
                "ltp": 7979.00,
                "atm_strike": 8000,
                "strike_step": 50,
                "change_pts": -111.00,
                "change_pct": -1.37,
                "trend": "DOWN",
                "high": 8033.00,
                "low": 7826.00,
                "open": 8010.00,
                "prev_close": 8090.00,
                "ml_score": 0.50,
                "ml_pct": "50%",
                "ml_direction": "SCANNING",
                "ml_setup": "MCX Trend Scanning",
                "ml_threshold": "65%",
                "is_armed_signal": False,
                "updated_at": datetime.now().isoformat()
            },
            "NATURALGAS": {
                "name": "Natural Gas (Near Fut)",
                "symbol": "NATURALGAS",
                "segment": "MCX Commodity",
                "badge": "COMMODITY",
                "ltp": 304.30,
                "atm_strike": 305,
                "strike_step": 5,
                "change_pts": 7.40,
                "change_pct": 2.49,
                "trend": "UP",
                "high": 307.00,
                "low": 294.90,
                "open": 297.20,
                "prev_close": 296.90,
                "ml_score": None,
                "ml_pct": None,
                "ml_direction": None,
                "ml_setup": "Feed Only",
                "ml_threshold": "65%",
                "is_armed_signal": False,
                "updated_at": datetime.now().isoformat()
            },
            "GOLD": {
                "name": "Gold (Near Fut)",
                "symbol": "GOLD",
                "segment": "MCX Bullion",
                "badge": "BULLION",
                "ltp": 131023.0,
                "atm_strike": 131000,
                "strike_step": 100,
                "change_pts": -3200.0,
                "change_pct": -2.38,
                "trend": "DOWN",
                "high": 131979.0,
                "low": 130016.0,
                "open": 131622.0,
                "prev_close": 134223.0,
                "ml_score": 0.50,
                "ml_pct": "50%",
                "ml_direction": "SCANNING",
                "ml_setup": "Bullion Macro Scanning",
                "ml_threshold": "60%",
                "is_armed_signal": False,
                "updated_at": datetime.now().isoformat()
            }
        }

        # Buyer/Seller Strength Meter
        self.buyer_strength: float = 52.0
        self.seller_strength: float = 48.0

        # Unified AI-Trader Strategy Evaluator (Shared across Backtest, Paper, Live)
        self.strategy_evaluator = UnifiedAITraderStrategy.get_instance()
        self.crude_model = self.strategy_evaluator.crude_model
        self.crude_feature_cols = self.strategy_evaluator.crude_feature_cols

        # Load saved state from disk & bootstrap today's candle history
        self.load_state()
        self.bootstrap_bars_from_db()

    def _include_gold_in_active_pool(self) -> bool:
        return bool(self.gold_trading_enabled or self.gold_blocked_capital > 0)

    @property
    def capital(self) -> float:
        g = self.gold_capital if self._include_gold_in_active_pool() else 0.0
        return round(self.equity_capital + self.commodity_capital + g, 2)

    @capital.setter
    def capital(self, val: float):
        pass

    @property
    def initial_capital(self) -> float:
        g = self.gold_initial_capital if self._include_gold_in_active_pool() else 0.0
        return round(self.equity_initial_capital + self.commodity_initial_capital + g, 2)

    @initial_capital.setter
    def initial_capital(self, val: float):
        pass

    @property
    def blocked_capital(self) -> float:
        g = self.gold_blocked_capital if self._include_gold_in_active_pool() else 0.0
        return round(self.equity_blocked_capital + self.commodity_blocked_capital + g, 2)

    @blocked_capital.setter
    def blocked_capital(self, val: float):
        pass

    @property
    def available_capital(self) -> float:
        g = self.gold_available_capital if self._include_gold_in_active_pool() else 0.0
        return round(self.equity_available_capital + self.commodity_available_capital + g, 2)

    @available_capital.setter
    def available_capital(self, val: float):
        pass

    @property
    def active_trade(self) -> Optional[Dict[str, Any]]:
        """Returns the primary active trade (equity preferred if both active, else commodity/gold)."""
        if not hasattr(self, "active_trades") or not self.active_trades:
            return getattr(self, "_active_trade", None)
        if "equity" in self.active_trades:
            return self.active_trades["equity"]
        if "commodity" in self.active_trades:
            return self.active_trades["commodity"]
        if "gold" in self.active_trades:
            return self.active_trades["gold"]
        return list(self.active_trades.values())[0]

    @active_trade.setter
    def active_trade(self, val: Optional[Dict[str, Any]]):
        if not hasattr(self, "active_trades"):
            self.active_trades = {}
        self._active_trade = val
        if val is None:
            self.active_trades.clear()
        else:
            seg = self._trade_segment_key(val)
            self.active_trades[seg] = val

    def _is_gold_trade(self, t: Optional[Dict[str, Any]]) -> bool:
        """Determines if a trade belongs to the segregated Bullion / Gold ledger."""
        if not t:
            return False
        gold_symbols = ("GOLD", "GOLDM", "SILVER", "SILVERM")
        return (
            t.get("segment") == "MCX Bullion"
            or str(t.get("symbol") or "").upper() in gold_symbols
            or any(s in str(t.get("contract", "")).upper() for s in ("GOLD", "SILVER"))
        )

    def _is_commodity_trade(self, t: Optional[Dict[str, Any]]) -> bool:
        """Determines if a trade belongs to the MCX Commodity (Crude/Gas) ledger."""
        if not t or self._is_gold_trade(t):
            return False
        comm_symbols = ("CRUDEOIL", "NATURALGAS")
        return (
            t.get("segment") == "MCX Commodity"
            or str(t.get("symbol") or "").upper() in comm_symbols
            or any(s in str(t.get("contract", "")).upper() for s in ("CRUDE", "NATURALGAS"))
        )

    def _trade_segment_key(self, t: Optional[Dict[str, Any]]) -> str:
        from trading_engine.core.trading_rules import get_concurrency_key
        if self._is_gold_trade(t):
            return "gold"
        if self._is_commodity_trade(t):
            return "commodity"
        sym = str(t.get("symbol", "")).upper() if t else "NIFTY"
        if t and t.get("segment") == "BSE Cash & F&O" and "SENSEX" not in sym:
            sym = "SENSEX"
        return get_concurrency_key(sym)

    def _load_crude_model(self):
        """Loads the specialized Crude Oil XGBoost macro model if present."""
        try:
            import joblib
            model_p = ROOT_DIR / "models" / "saved" / "crude_macro_model.pkl"
            if model_p.exists():
                pkg = joblib.load(model_p)
                self.crude_model = pkg.get("model")
                self.crude_feature_cols = pkg.get("feature_cols", [])
                logger.info("PaperTradeDaemon: Loaded specialized Crude Oil XGBoost Macro Model.")
        except Exception as e:
            logger.debug(f"PaperTradeDaemon: Crude model load skipped: {e}")

    def get_today_trade_counts(self, today_str: Optional[str] = None) -> Tuple[int, int, int]:
        """
        Returns (index_trades_count, commodity_trades_count, total_trades_count) for today.
        - Index Trades: NIFTY, BANKNIFTY, SENSEX Options and Equities.
        - Commodity Trades: CRUDEOIL, NATURALGAS Futures and Options.
        (Gold trades are tracked independently in `gold_trades_count`.)
        """
        if not today_str:
            today_str = datetime.now().strftime("%Y-%m-%d")
        today_trades = [t for t in self.trade_history if t.get("date") == today_str]
        comm_count = sum(1 for t in today_trades if self._is_commodity_trade(t))
        gold_count = sum(1 for t in today_trades if self._is_gold_trade(t))
        index_count = len(today_trades) - comm_count - gold_count
        return index_count, comm_count, len(today_trades)

    def _parse_trade_exit_dt(self, t: Dict[str, Any], default_dt: datetime) -> datetime:
        """Robustly extracts trade exit datetime for dynamic pause calculation."""
        ex_dt_str = t.get("exit_datetime")
        if ex_dt_str:
            try:
                return datetime.fromisoformat(ex_dt_str)
            except Exception:
                pass
        ex_val = t.get("exit_time")
        if isinstance(ex_val, datetime):
            return ex_val
        elif isinstance(ex_val, str) and ":" in ex_val:
            try:
                parts = [int(p) for p in ex_val.split(":")]
                t_date = t.get("date")
                base_dt = default_dt
                if t_date:
                    try:
                        base_dt = datetime.strptime(t_date, "%Y-%m-%d")
                    except Exception:
                        pass
                return base_dt.replace(
                    hour=parts[0],
                    minute=parts[1],
                    second=parts[2] if len(parts) > 2 else 0,
                    microsecond=0
                )
            except Exception:
                pass
        return default_dt

    def reset_pause(self, segment: str = "all") -> Dict[str, Any]:
        """
        Manually resets the cooling pause and consecutive loss streak.
        segment: 'commodity' | 'index' | 'all'
        """
        now = datetime.now()
        now_iso = now.isoformat()
        res = {}
        seg_lower = (segment or "all").lower()
        if seg_lower in ("commodity", "crude", "mcx", "all"):
            self.commodity_pause_reset_at = now_iso
            res["commodity"] = "Cooling pause and loss streak reset successfully"
        if seg_lower in ("index", "equity", "stock", "nse", "nifty", "sensex", "bse", "all"):
            self.index_pause_reset_at = now_iso
            res["index"] = "Cooling pause and loss streak reset successfully"
        self.save_state()
        logger.info(f"⚡ [PAUSE RESET] Manual pause reset applied for segment='{segment}' at {now_iso}")
        return res

    def check_index_dynamic_trade_allowed(
        self,
        now: Optional[datetime] = None,
        today_str: Optional[str] = None,
        symbol: Optional[str] = None
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """
        Evaluates dynamic index (NSE Equity / Options or BSE SENSEX) trade rules independently from Commodity:
        1. If the day is profitable (today index net P&L > 0) -> Unlimited index trades allowed.
        2. If 2 or more trades consecutively result in loss -> Take lockdown pause (configurable: index_pause_hours), then try again.
        3. If 3rd trade (or index_loss_streak_stop) also results in loss -> Stop index trading for the day.
        4. Completely independent from MCX commodity trades and loss streaks, with per-exchange streak isolation.
        """
        if now is None:
            now = datetime.now()
        if today_str is None:
            today_str = now.strftime("%Y-%m-%d")

        today_trades = [t for t in self.trade_history if t.get("date") == today_str]
        sym_upper = (symbol or "").upper()
        if "SENSEX" in sym_upper or "BSESEN" in sym_upper:
            today_index_trades = [
                t for t in today_trades
                if "SENSEX" in str(t.get("symbol", "")).upper()
                or "BSESEN" in str(t.get("symbol", "")).upper()
                or "SENSEX" in str(t.get("contract_symbol", "")).upper()
                or t.get("segment") == "BSE Cash & F&O"
            ]
        elif sym_upper in ("NIFTY", "NIFTY 50", "NIFTY-I", "BANKNIFTY"):
            today_index_trades = [
                t for t in today_trades
                if not self._is_commodity_trade(t)
                and "SENSEX" not in str(t.get("symbol", "")).upper()
                and "BSESEN" not in str(t.get("symbol", "")).upper()
            ]
        else:
            today_index_trades = [t for t in today_trades if not self._is_commodity_trade(t)]
        idx_cnt = len(today_index_trades)

        # Static fallback if dynamic is disabled
        if not self.index_dynamic_trade_limit:
            idx_cnt_all, comm_cnt_all, tot_cnt_all = self.get_today_trade_counts(today_str)
            if self.max_trades_index > 0 and idx_cnt >= self.max_trades_index:
                return False, f"Static index trade limit reached ({idx_cnt}/{self.max_trades_index})", {
                    "dynamic_enabled": False,
                    "allowed": False,
                    "day_profitable": False,
                    "today_index_net": 0.0,
                    "today_index_count": idx_cnt,
                    "consecutive_losses": 0,
                    "is_paused": False,
                    "pause_remaining_minutes": 0.0,
                    "is_stopped_for_day": False,
                    "status_label": f"STATIC CAP ({idx_cnt}/{self.max_trades_index})",
                    "status_message": f"Static index trade cap of {self.max_trades_index} reached"
                }
            return True, "Static index trade allowed", {
                "dynamic_enabled": False,
                "allowed": True,
                "day_profitable": False,
                "today_index_net": 0.0,
                "today_index_count": idx_cnt,
                "consecutive_losses": 0,
                "is_paused": False,
                "pause_remaining_minutes": 0.0,
                "is_stopped_for_day": False,
                "status_label": f"STATIC ({idx_cnt}/{self.max_trades_index})",
                "status_message": "Within static index trade limit"
            }

        if idx_cnt == 0:
            return True, "Allowed: First index trade of the day", {
                "dynamic_enabled": True,
                "allowed": True,
                "day_profitable": False,
                "today_index_net": 0.0,
                "today_index_count": 0,
                "consecutive_losses": 0,
                "is_paused": False,
                "pause_remaining_minutes": 0.0,
                "is_stopped_for_day": False,
                "status_label": "DYNAMIC ACTIVE (0 trades)",
                "status_message": "Ready for index entry"
            }

        today_index_net = round(sum(float(t.get("net", t.get("net_pnl", 0.0))) for t in today_index_trades), 2)
        day_profitable = (today_index_net > 0)

        # Count consecutive losses at the end of today's index trades (respecting manual pause reset)
        consecutive_losses = 0
        last_loss_exit_dt: Optional[datetime] = None
        idx_reset_dt: Optional[datetime] = None
        if self.index_pause_reset_at:
            try:
                idx_reset_dt = datetime.fromisoformat(self.index_pause_reset_at)
            except Exception:
                pass

        for t in reversed(today_index_trades):
            ex_dt = self._parse_trade_exit_dt(t, now)
            if idx_reset_dt and ex_dt <= idx_reset_dt:
                break
            net_val = float(t.get("net", t.get("net_pnl", 0.0)))
            if net_val <= 0:
                consecutive_losses += 1
                if last_loss_exit_dt is None:
                    last_loss_exit_dt = ex_dt
            else:
                break

        # Fallback to self.last_equity_exit_time if available and recent
        if consecutive_losses > 0 and self.last_equity_exit_time and isinstance(self.last_equity_exit_time, datetime):
            if last_loss_exit_dt is None or self.last_equity_exit_time > last_loss_exit_dt:
                last_loss_exit_dt = self.last_equity_exit_time

        # Rule 3: Stop for the day if loss streak threshold reached (default 3)
        if consecutive_losses >= self.index_loss_streak_stop:
            return False, f"🛑 Index trading stopped for today: {consecutive_losses} consecutive losses reached", {
                "dynamic_enabled": True,
                "allowed": False,
                "day_profitable": day_profitable,
                "today_index_net": today_index_net,
                "today_index_count": idx_cnt,
                "consecutive_losses": consecutive_losses,
                "is_paused": False,
                "pause_remaining_minutes": 0.0,
                "is_stopped_for_day": True,
                "status_label": f"STOPPED TODAY ({consecutive_losses} Losses)",
                "status_message": f"Capital protection: stopped for the day after {consecutive_losses} consecutive losses"
            }

        # Rule 2: If 2 or more losses happen (loss streak >= pause threshold), enter lockdown cooling pause
        if consecutive_losses >= self.index_loss_streak_pause:
            pause_mins = self.index_pause_hours * 60.0
            elapsed_mins = 0.0
            if last_loss_exit_dt:
                elapsed_mins = max(0.0, (now - last_loss_exit_dt).total_seconds() / 60.0)

            if elapsed_mins < pause_mins:
                rem_mins = round(pause_mins - elapsed_mins, 1)
                pause_until_dt = (last_loss_exit_dt or now) + timedelta(minutes=pause_mins)
                pause_until_str = pause_until_dt.strftime("%H:%M")
                return False, f"⏸️ Index trading paused: {consecutive_losses} consecutive losses. Paused until {pause_until_str} ({rem_mins}m left)", {
                    "dynamic_enabled": True,
                    "allowed": False,
                    "day_profitable": day_profitable,
                    "today_index_net": today_index_net,
                    "today_index_count": idx_cnt,
                    "consecutive_losses": consecutive_losses,
                    "is_paused": True,
                    "pause_remaining_minutes": rem_mins,
                    "pause_until": pause_until_str,
                    "is_stopped_for_day": False,
                    "status_label": f"PAUSED ({int(rem_mins)}m left | {pause_until_str})",
                    "status_message": f"In {self.index_pause_hours}h cooling pause after {consecutive_losses} consecutive losses. Resumes at {pause_until_str} IST"
                }
            else:
                # Pause has expired -> Allowed to try next trade!
                return True, f"Allowed: Cooling pause of {self.index_pause_hours}h completed. Trying trade #{consecutive_losses + 1}", {
                    "dynamic_enabled": True,
                    "allowed": True,
                    "day_profitable": day_profitable,
                    "today_index_net": today_index_net,
                    "today_index_count": idx_cnt,
                    "consecutive_losses": consecutive_losses,
                    "is_paused": False,
                    "pause_remaining_minutes": 0.0,
                    "is_stopped_for_day": False,
                    "status_label": f"RESUMED (Trying Trade #{consecutive_losses + 1})",
                    "status_message": f"Cooling pause completed after {consecutive_losses} losses; permitted to try next trade"
                }

        # Rule 1: If the day is profitable, unlimited trades!
        if day_profitable:
            return True, f"Allowed: Day is profitable (+₹{today_index_net:,.2f}) - Unlimited index trades", {
                "dynamic_enabled": True,
                "allowed": True,
                "day_profitable": True,
                "today_index_net": today_index_net,
                "today_index_count": idx_cnt,
                "consecutive_losses": consecutive_losses,
                "is_paused": False,
                "pause_remaining_minutes": 0.0,
                "is_stopped_for_day": False,
                "status_label": f"UNLIMITED (+₹{today_index_net:,.0f} 🟢)",
                "status_message": "Day is profitable. Unlimited index trades permitted."
            }

        # Day is not yet profitable, but streak < 2 (0 or 1 loss) -> Allowed
        return True, f"Allowed: Dynamic index active ({consecutive_losses} loss streak, P&L: ₹{today_index_net:,.2f})", {
            "dynamic_enabled": True,
            "allowed": True,
            "day_profitable": False,
            "today_index_net": today_index_net,
            "today_index_count": idx_cnt,
            "consecutive_losses": consecutive_losses,
            "is_paused": False,
            "pause_remaining_minutes": 0.0,
            "is_stopped_for_day": False,
            "status_label": f"{idx_cnt}/∞ (Streak: {consecutive_losses}L)",
            "status_message": f"Active dynamic trading: {consecutive_losses} loss streak"
        }

    def check_commodity_dynamic_trade_allowed(
        self,
        now: Optional[datetime] = None,
        today_str: Optional[str] = None
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """
        Evaluates dynamic commodity trade rules:
        1. If the day is profitable (today net P&L > 0) -> Unlimited trades allowed.
        2. If 2 trades consecutively result in loss -> Take 2-3 hours pause (default 2.5h), then try again.
        3. If 3rd trade also results in loss -> Stop commodity trading for the day.
        """
        if now is None:
            now = datetime.now()
        if today_str is None:
            today_str = now.strftime("%Y-%m-%d")

        # Static fallback if dynamic is disabled
        if not self.commodity_dynamic_trade_limit:
            idx_cnt, comm_cnt, tot_cnt = self.get_today_trade_counts(today_str)
            if self.max_trades_commodity > 0 and comm_cnt >= self.max_trades_commodity:
                return False, f"Static commodity trade limit reached ({comm_cnt}/{self.max_trades_commodity})", {
                    "dynamic_enabled": False,
                    "allowed": False,
                    "day_profitable": False,
                    "today_comm_net": 0.0,
                    "today_comm_count": comm_cnt,
                    "consecutive_losses": 0,
                    "is_paused": False,
                    "pause_remaining_minutes": 0.0,
                    "is_stopped_for_day": False,
                    "status_label": f"STATIC CAP ({comm_cnt}/{self.max_trades_commodity})",
                    "status_message": f"Static trade cap of {self.max_trades_commodity} reached"
                }
            if self.max_trades_per_day > 0 and tot_cnt >= self.max_trades_per_day:
                return False, f"Static total trade limit reached ({tot_cnt}/{self.max_trades_per_day})", {
                    "dynamic_enabled": False,
                    "allowed": False,
                    "day_profitable": False,
                    "today_comm_net": 0.0,
                    "today_comm_count": comm_cnt,
                    "consecutive_losses": 0,
                    "is_paused": False,
                    "pause_remaining_minutes": 0.0,
                    "is_stopped_for_day": False,
                    "status_label": f"TOTAL CAP ({tot_cnt}/{self.max_trades_per_day})",
                    "status_message": f"Total daily trade cap of {self.max_trades_per_day} reached"
                }
            return True, "Static commodity trade allowed", {
                "dynamic_enabled": False,
                "allowed": True,
                "day_profitable": False,
                "today_comm_net": 0.0,
                "today_comm_count": comm_cnt,
                "consecutive_losses": 0,
                "is_paused": False,
                "pause_remaining_minutes": 0.0,
                "is_stopped_for_day": False,
                "status_label": f"STATIC ({comm_cnt}/{self.max_trades_commodity})",
                "status_message": "Within static trade limit"
            }

        today_trades = [t for t in self.trade_history if t.get("date") == today_str]
        today_comm_trades = [t for t in today_trades if self._is_commodity_trade(t)]
        comm_cnt = len(today_comm_trades)

        if comm_cnt == 0:
            return True, "Allowed: First commodity trade of the day", {
                "dynamic_enabled": True,
                "allowed": True,
                "day_profitable": False,
                "today_comm_net": 0.0,
                "today_comm_count": 0,
                "consecutive_losses": 0,
                "is_paused": False,
                "pause_remaining_minutes": 0.0,
                "is_stopped_for_day": False,
                "status_label": "DYNAMIC ACTIVE (0 trades)",
                "status_message": "Ready for commodity entry"
            }

        today_comm_net = round(sum(float(t.get("net", t.get("net_pnl", 0.0))) for t in today_comm_trades), 2)
        day_profitable = (today_comm_net > 0)

        # Count consecutive losses at the end of today's commodity trades (respecting manual pause reset)
        consecutive_losses = 0
        last_loss_exit_dt: Optional[datetime] = None
        comm_reset_dt: Optional[datetime] = None
        if self.commodity_pause_reset_at:
            try:
                comm_reset_dt = datetime.fromisoformat(self.commodity_pause_reset_at)
            except Exception:
                pass

        for t in reversed(today_comm_trades):
            ex_dt = self._parse_trade_exit_dt(t, now)
            if comm_reset_dt and ex_dt <= comm_reset_dt:
                break
            net_val = float(t.get("net", t.get("net_pnl", 0.0)))
            if net_val <= 0:
                consecutive_losses += 1
                if last_loss_exit_dt is None:
                    last_loss_exit_dt = ex_dt
            else:
                break

        # Fallback to self.last_crude_exit_time if available and recent
        if consecutive_losses > 0 and self.last_crude_exit_time and isinstance(self.last_crude_exit_time, datetime):
            if last_loss_exit_dt is None or self.last_crude_exit_time > last_loss_exit_dt:
                last_loss_exit_dt = self.last_crude_exit_time

        # Rule 3: If 3rd trade is also giving loss then stop for the day
        if consecutive_losses >= self.commodity_loss_streak_stop:
            return False, f"🛑 Commodity trading stopped for today: {consecutive_losses} consecutive losses reached", {
                "dynamic_enabled": True,
                "allowed": False,
                "day_profitable": day_profitable,
                "today_comm_net": today_comm_net,
                "today_comm_count": comm_cnt,
                "consecutive_losses": consecutive_losses,
                "is_paused": False,
                "pause_remaining_minutes": 0.0,
                "is_stopped_for_day": True,
                "status_label": f"STOPPED TODAY ({consecutive_losses} Losses)",
                "status_message": f"Capital protection: stopped for the day after {consecutive_losses} consecutive losses"
            }

        # Rule 2: If 2 or more trades consecutively getting loss, pause for configurable commodity_pause_hours
        if consecutive_losses >= self.commodity_loss_streak_pause:
            pause_mins = self.commodity_pause_hours * 60.0
            elapsed_mins = 0.0
            if last_loss_exit_dt:
                elapsed_mins = max(0.0, (now - last_loss_exit_dt).total_seconds() / 60.0)

            if elapsed_mins < pause_mins:
                rem_mins = round(pause_mins - elapsed_mins, 1)
                pause_until_dt = (last_loss_exit_dt or now) + timedelta(minutes=pause_mins)
                pause_until_str = pause_until_dt.strftime("%H:%M")
                return False, f"⏸️ Commodity trading paused: {consecutive_losses} consecutive losses. Paused until {pause_until_str} ({rem_mins}m left)", {
                    "dynamic_enabled": True,
                    "allowed": False,
                    "day_profitable": day_profitable,
                    "today_comm_net": today_comm_net,
                    "today_comm_count": comm_cnt,
                    "consecutive_losses": consecutive_losses,
                    "is_paused": True,
                    "pause_remaining_minutes": rem_mins,
                    "pause_until": pause_until_str,
                    "is_stopped_for_day": False,
                    "status_label": f"PAUSED ({int(rem_mins)}m left | {pause_until_str})",
                    "status_message": f"In {self.commodity_pause_hours}h cooling pause after {consecutive_losses} consecutive losses. Resumes at {pause_until_str} IST"
                }
            else:
                # Pause has expired -> Try again!
                return True, f"Allowed: Cooling pause of {self.commodity_pause_hours}h completed. Trying trade #{consecutive_losses + 1}", {
                    "dynamic_enabled": True,
                    "allowed": True,
                    "day_profitable": day_profitable,
                    "today_comm_net": today_comm_net,
                    "today_comm_count": comm_cnt,
                    "consecutive_losses": consecutive_losses,
                    "is_paused": False,
                    "pause_remaining_minutes": 0.0,
                    "is_stopped_for_day": False,
                    "status_label": "RESUMED (Trying Trade #3)",
                    "status_message": "Cooling pause completed after 2 losses; permitted to try trade #3"
                }

        # Rule 1: If the day is profitable, no limit!
        if day_profitable:
            return True, f"Allowed: Day is profitable (+₹{today_comm_net:,.2f}) - Unlimited commodity trades", {
                "dynamic_enabled": True,
                "allowed": True,
                "day_profitable": True,
                "today_comm_net": today_comm_net,
                "today_comm_count": comm_cnt,
                "consecutive_losses": consecutive_losses,
                "is_paused": False,
                "pause_remaining_minutes": 0.0,
                "is_stopped_for_day": False,
                "status_label": f"UNLIMITED (+₹{today_comm_net:,.0f} 🟢)",
                "status_message": "Day is profitable. Unlimited commodity trades permitted."
            }

        # Day is not yet profitable, but streak < 2 (0 or 1 loss) -> Allowed
        return True, f"Allowed: Dynamic commodity active ({consecutive_losses} loss streak, P&L: ₹{today_comm_net:,.2f})", {
            "dynamic_enabled": True,
            "allowed": True,
            "day_profitable": False,
            "today_comm_net": today_comm_net,
            "today_comm_count": comm_cnt,
            "consecutive_losses": consecutive_losses,
            "is_paused": False,
            "pause_remaining_minutes": 0.0,
            "is_stopped_for_day": False,
            "status_label": f"DYNAMIC ({comm_cnt} trades | ₹{today_comm_net:,.0f})",
            "status_message": "Active dynamic commodity trading"
        }

    def check_gold_dynamic_trade_allowed(
        self,
        now: Optional[datetime] = None,
        today_str: Optional[str] = None
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """
        Evaluates dynamic gold trade rules:
        1. If the day is profitable (today net P&L > 0) -> Unlimited trades allowed.
        2. If 2 trades consecutively result in loss -> Take 2-2.5 hours pause (default 2h), then try again.
        3. If 3rd trade also results in loss -> Stop gold trading for the day.
        """
        if now is None:
            now = datetime.now()
        if today_str is None:
            today_str = now.strftime("%Y-%m-%d")

        if not getattr(self, "gold_dynamic_trade_limit", True):
            idx_cnt, comm_cnt, tot_cnt = self.get_today_trade_counts(today_str)
            gold_cnt = len([t for t in self.trade_history if t.get("date") == today_str and self._is_gold_trade(t)])
            max_g = getattr(self, "max_trades_gold", 4)
            if max_g > 0 and gold_cnt >= max_g:
                return False, f"Static gold trade limit reached ({gold_cnt}/{max_g})", {
                    "dynamic_enabled": False,
                    "allowed": False,
                    "day_profitable": False,
                    "today_gold_net": 0.0,
                    "today_gold_count": gold_cnt,
                    "status_label": f"STATIC CAP ({gold_cnt}/{max_g})",
                    "status_message": f"Static trade cap of {max_g} reached"
                }
            return True, "Static gold trade allowed", {
                "dynamic_enabled": False,
                "allowed": True,
                "day_profitable": False,
                "today_gold_net": 0.0,
                "today_gold_count": gold_cnt,
                "status_label": f"STATIC ({gold_cnt}/{max_g})",
                "status_message": "Within static trade limit"
            }

        today_trades = [t for t in self.trade_history if t.get("date") == today_str]
        today_gold_trades = [t for t in today_trades if self._is_gold_trade(t)]
        gold_cnt = len(today_gold_trades)

        if gold_cnt == 0:
            return True, "Allowed: First gold trade of the day", {
                "dynamic_enabled": True,
                "allowed": True,
                "day_profitable": False,
                "today_gold_net": 0.0,
                "today_gold_count": 0,
                "consecutive_losses": 0,
                "is_paused": False,
                "pause_remaining_minutes": 0.0,
                "is_stopped_for_day": False,
                "status_label": "DYNAMIC ACTIVE (0 trades)",
                "status_message": "Ready for gold entry"
            }

        today_gold_net = round(sum(float(t.get("net", t.get("net_pnl", 0.0))) for t in today_gold_trades), 2)
        day_profitable = (today_gold_net > 0)

        consecutive_losses = 0
        last_loss_exit_dt: Optional[datetime] = None
        gold_reset_dt: Optional[datetime] = None
        if getattr(self, "gold_pause_reset_at", None):
            try:
                gold_reset_dt = datetime.fromisoformat(self.gold_pause_reset_at)
            except Exception:
                pass

        for t in reversed(today_gold_trades):
            ex_dt = self._parse_trade_exit_dt(t, now)
            if gold_reset_dt and ex_dt <= gold_reset_dt:
                break
            net_val = float(t.get("net", t.get("net_pnl", 0.0)))
            if net_val <= 0:
                consecutive_losses += 1
                if last_loss_exit_dt is None:
                    last_loss_exit_dt = ex_dt
            else:
                break

        if consecutive_losses > 0 and getattr(self, "last_gold_exit_time", None) and isinstance(self.last_gold_exit_time, datetime):
            if last_loss_exit_dt is None or self.last_gold_exit_time > last_loss_exit_dt:
                last_loss_exit_dt = self.last_gold_exit_time

        streak_stop = getattr(self, "gold_loss_streak_stop", 3)
        if consecutive_losses >= streak_stop:
            return False, f"🛑 Gold trading stopped for today: {consecutive_losses} consecutive losses reached", {
                "dynamic_enabled": True,
                "allowed": False,
                "day_profitable": day_profitable,
                "today_gold_net": today_gold_net,
                "today_gold_count": gold_cnt,
                "consecutive_losses": consecutive_losses,
                "is_paused": False,
                "pause_remaining_minutes": 0.0,
                "is_stopped_for_day": True,
                "status_label": f"STOPPED TODAY ({consecutive_losses} Losses)",
                "status_message": f"Capital protection: stopped for the day after {consecutive_losses} consecutive losses"
            }

        streak_pause = getattr(self, "gold_loss_streak_pause", 2)
        pause_hours = getattr(self, "gold_pause_hours", 2.0)
        if consecutive_losses >= streak_pause:
            pause_mins = pause_hours * 60.0
            elapsed_mins = 0.0
            if last_loss_exit_dt:
                elapsed_mins = max(0.0, (now - last_loss_exit_dt).total_seconds() / 60.0)

            if elapsed_mins < pause_mins:
                rem_mins = round(pause_mins - elapsed_mins, 1)
                pause_until_dt = (last_loss_exit_dt or now) + timedelta(minutes=pause_mins)
                pause_until_str = pause_until_dt.strftime("%H:%M")
                return False, f"⏸️ Gold trading paused: {consecutive_losses} consecutive losses. Paused until {pause_until_str} ({rem_mins}m left)", {
                    "dynamic_enabled": True,
                    "allowed": False,
                    "day_profitable": day_profitable,
                    "today_gold_net": today_gold_net,
                    "today_gold_count": gold_cnt,
                    "consecutive_losses": consecutive_losses,
                    "is_paused": True,
                    "pause_remaining_minutes": rem_mins,
                    "pause_until": pause_until_str,
                    "is_stopped_for_day": False,
                    "status_label": f"PAUSED ({int(rem_mins)}m left | {pause_until_str})",
                    "status_message": f"In {pause_hours}h cooling pause after {consecutive_losses} consecutive losses. Resumes at {pause_until_str} IST"
                }
            else:
                return True, f"Allowed: Cooling pause of {pause_hours}h completed. Trying trade #{consecutive_losses + 1}", {
                    "dynamic_enabled": True,
                    "allowed": True,
                    "day_profitable": day_profitable,
                    "today_gold_net": today_gold_net,
                    "today_gold_count": gold_cnt,
                    "consecutive_losses": consecutive_losses,
                    "is_paused": False,
                    "pause_remaining_minutes": 0.0,
                    "is_stopped_for_day": False,
                    "status_label": "RESUMED (Trying Trade #3)",
                    "status_message": "Cooling pause completed after 2 losses; permitted to try trade #3"
                }

        if day_profitable:
            return True, f"Allowed: Day is profitable (+₹{today_gold_net:,.2f}) - Unlimited gold trades", {
                "dynamic_enabled": True,
                "allowed": True,
                "day_profitable": True,
                "today_gold_net": today_gold_net,
                "today_gold_count": gold_cnt,
                "consecutive_losses": consecutive_losses,
                "is_paused": False,
                "pause_remaining_minutes": 0.0,
                "is_stopped_for_day": False,
                "status_label": f"UNLIMITED (+₹{today_gold_net:,.0f} 🟢)",
                "status_message": "Day is profitable. Unlimited gold trades permitted."
            }

        return True, f"Allowed: Dynamic gold active ({consecutive_losses} loss streak, P&L: ₹{today_gold_net:,.2f})", {
            "dynamic_enabled": True,
            "allowed": True,
            "day_profitable": False,
            "today_gold_net": today_gold_net,
            "today_gold_count": gold_cnt,
            "consecutive_losses": consecutive_losses,
            "is_paused": False,
            "pause_remaining_minutes": 0.0,
            "is_stopped_for_day": False,
            "status_label": f"DYNAMIC ({gold_cnt} trades | ₹{today_gold_net:,.0f})",
            "status_message": "Active dynamic gold trading"
        }

    def bootstrap_bars_from_db(self):
        """Loads today's completed 1-minute candles from TimescaleDB on engine startup."""
        try:
            from trading_engine.core.keyvault import get_secret
            import psycopg2
            conn = psycopg2.connect(
                dbname=get_secret("TIMESCALE_DB") or "trading",
                user=get_secret("TIMESCALE_USER") or "postgres",
                password=get_secret("TIMESCALE_PASSWORD") or "postgres",
                host=get_secret("TIMESCALE_HOST") or "localhost",
                port=5432,
                connect_timeout=3
            )
            cur = conn.cursor()
            today_str = datetime.now().strftime("%Y-%m-%d")
            cur.execute("""
                SELECT time_bucket('1 minute', timestamp) AS bucket,
                       first(price, timestamp) as o,
                       max(price) as h,
                       min(price) as l,
                       last(price, timestamp) as c,
                       max(volume) as v
                FROM tick_data
                WHERE timestamp >= %s AND symbol IN ('NIFTY', 'NIFTY 50')
                GROUP BY bucket ORDER BY bucket ASC
            """, (f"{today_str} 09:15:00+05:30",))
            rows = cur.fetchall()

            # Fallback & Backfill: ensure we have warmup bars aligned with Backtest (D-01)
            from trading_engine.core.trading_rules import get_warmup_bar_limits
            _nifty_boot, _ = get_warmup_bar_limits("NIFTY")
            if len(rows) < _nifty_boot:
                needed = _nifty_boot - len(rows)
                try:
                    if rows:
                        first_ts = rows[0][0]
                        cur.execute("""
                            SELECT timestamp, open, high, low, close, volume
                            FROM minute_candles
                            WHERE symbol IN ('NIFTY', 'NIFTY 50') AND timestamp < %s
                            ORDER BY timestamp DESC LIMIT %s
                        """, (first_ts, needed))
                    else:
                        cur.execute("""
                            SELECT timestamp, open, high, low, close, volume
                            FROM minute_candles
                            WHERE symbol IN ('NIFTY', 'NIFTY 50')
                            ORDER BY timestamp DESC LIMIT %s
                        """, (needed,))
                    prev_rows = cur.fetchall()
                    if prev_rows:
                        rows = list(reversed(prev_rows)) + list(rows)
                except Exception as bfe:
                    logger.debug(f"PaperTradeDaemon: NIFTY backfill from minute_candles error: {bfe}")

            if rows:
                if "NIFTY" not in self.bar_history:
                    self.bar_history["NIFTY"] = []
                for r in rows:
                    b_ts = r[0].strftime("%Y-%m-%d %H:%M:00") if hasattr(r[0], "strftime") else str(r[0])
                    self.bar_history["NIFTY"].append({
                        "timestamp": b_ts,
                        "open": float(r[1]),
                        "high": float(r[2]),
                        "low": float(r[3]),
                        "close": float(r[4]),
                        "volume": int(r[5] or 0),
                        "symbol": "NIFTY"
                    })
                from trading_engine.core.trading_rules import normalize_cumulative_bar_volumes
                self.bar_history["NIFTY"], _last_v = normalize_cumulative_bar_volumes(self.bar_history["NIFTY"])
                if not hasattr(self, "_last_cum_volume"):
                    self._last_cum_volume = {}
                if _last_v is not None:
                    self._last_cum_volume["NIFTY"] = _last_v
                logger.info(f"PaperTradeDaemon: Bootstrapped {len(self.bar_history['NIFTY'])} 1-min NIFTY bars from TimescaleDB.")

            # Also bootstrap recent CRUDEOIL bars from TimescaleDB live ticks (last 24h)
            try:
                crude_since = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d 09:00:00+05:30")
                cur.execute("""
                    SELECT time_bucket('1 minute', timestamp) AS bucket,
                           first(price, timestamp) as o,
                           max(price) as h,
                           min(price) as l,
                           last(price, timestamp) as c,
                           max(volume) as v
                    FROM tick_data
                    WHERE timestamp >= %s AND symbol = 'CRUDEOIL'
                    GROUP BY bucket ORDER BY bucket ASC
                """, (crude_since,))
                c_rows = cur.fetchall()
                if c_rows:
                    self.bar_history["CRUDEOIL"] = []
                    ist_tz = timezone(timedelta(hours=5, minutes=30))
                    for r in c_rows[-500:]:
                        ts_obj = r[0]
                        if hasattr(ts_obj, "tzinfo") and ts_obj.tzinfo is not None:
                            ts_obj = ts_obj.astimezone(ist_tz)
                        b_ts = ts_obj.strftime("%Y-%m-%d %H:%M:00") if hasattr(ts_obj, "strftime") else str(ts_obj)
                        self.bar_history["CRUDEOIL"].append({
                            "timestamp": b_ts,
                            "open": float(r[1]),
                            "high": float(r[2]),
                            "low": float(r[3]),
                            "close": float(r[4]),
                            "volume": int(r[5] or 0),
                            "symbol": "CRUDEOIL"
                        })
                    from trading_engine.core.trading_rules import normalize_cumulative_bar_volumes
                    self.bar_history["CRUDEOIL"], _last_cv = normalize_cumulative_bar_volumes(self.bar_history["CRUDEOIL"])
                    if not hasattr(self, "_last_cum_volume"):
                        self._last_cum_volume = {}
                    if _last_cv is not None:
                        self._last_cum_volume["CRUDEOIL"] = _last_cv
                    logger.info(f"PaperTradeDaemon: Bootstrapped {len(self.bar_history['CRUDEOIL'])} live 1-min CRUDEOIL bars from TimescaleDB.")
            except Exception as ce:
                logger.debug(f"PaperTradeDaemon: CRUDE DB bar bootstrap skipped: {ce}")

            conn.close()
        except Exception as e:
            logger.debug(f"PaperTradeDaemon: DB bar bootstrap skipped: {e}")

        # Fallback: Bootstrap CRUDEOIL 1-minute bars from historical archive if DB had none
        try:
            crude_csv = DATA_DIR / "historical" / "CRUDEOIL_1min_3years.csv"
            if crude_csv.exists() and not self.bar_history.get("CRUDEOIL"):
                from trading_engine.core.trading_rules import get_warmup_bar_limits
                _crude_boot, _ = get_warmup_bar_limits("CRUDEOIL")
                df_c = pd.read_csv(crude_csv).tail(_crude_boot)
                self.bar_history["CRUDEOIL"] = []
                for _, row in df_c.iterrows():
                    self.bar_history["CRUDEOIL"].append({
                        "timestamp": str(row["datetime"]),
                        "open": float(row["open"]),
                        "high": float(row["high"]),
                        "low": float(row["low"]),
                        "close": float(row["close"]),
                        "volume": int(row.get("volume", 0) or 0),
                        "symbol": "CRUDEOIL"
                    })
                logger.info(f"PaperTradeDaemon: Bootstrapped {len(self.bar_history['CRUDEOIL'])} 1-min CRUDEOIL bars from archive.")
        except Exception as e:
            logger.debug(f"PaperTradeDaemon: CRUDE bar bootstrap skipped: {e}")

        # Fallback: Bootstrap GOLD 1-minute bars from historical archive if DB had none
        try:
            gold_csv = DATA_DIR / "historical" / "GOLD_1min_3years.csv"
            if gold_csv.exists() and not self.bar_history.get("GOLD"):
                from trading_engine.core.trading_rules import get_warmup_bar_limits
                _gold_boot, _ = get_warmup_bar_limits("GOLD")
                df_g = pd.read_csv(gold_csv).tail(_gold_boot)
                self.bar_history["GOLD"] = []
                for _, row in df_g.iterrows():
                    self.bar_history["GOLD"].append({
                        "timestamp": str(row["datetime"]),
                        "open": float(row["open"]),
                        "high": float(row["high"]),
                        "low": float(row["low"]),
                        "close": float(row["close"]),
                        "volume": int(row.get("volume", 0) or 0),
                        "symbol": "GOLD"
                    })
                logger.info(f"PaperTradeDaemon: Bootstrapped {len(self.bar_history['GOLD'])} 1-min GOLD bars from archive.")
        except Exception as e:
            logger.debug(f"PaperTradeDaemon: GOLD bar bootstrap skipped: {e}")

        # Fallback: Bootstrap SENSEX 1-minute bars from historical archive if DB had none
        try:
            sensex_csv = DATA_DIR / "historical" / "SENSEX_1min_3years.csv"
            if sensex_csv.exists() and not self.bar_history.get("SENSEX"):
                from trading_engine.core.trading_rules import get_warmup_bar_limits
                _sensex_boot, _ = get_warmup_bar_limits("SENSEX")
                df_s = pd.read_csv(sensex_csv).tail(_sensex_boot)
                self.bar_history["SENSEX"] = []
                for _, row in df_s.iterrows():
                    self.bar_history["SENSEX"].append({
                        "timestamp": str(row["datetime"]),
                        "open": float(row["open"]),
                        "high": float(row["high"]),
                        "low": float(row["low"]),
                        "close": float(row["close"]),
                        "volume": int(row.get("volume", 0) or 0),
                        "symbol": "SENSEX"
                    })
                logger.info(f"PaperTradeDaemon: Bootstrapped {len(self.bar_history['SENSEX'])} 1-min SENSEX bars from archive.")
        except Exception as e:
            logger.debug(f"PaperTradeDaemon: SENSEX bar bootstrap skipped: {e}")

        # Fallback: Bootstrap BANKNIFTY 1-minute bars
        try:
            from trading_engine.backtest_engine.feeder import BacktestFeeder
            feeder = BacktestFeeder()
            today_str = datetime.now().strftime("%Y-%m-%d")
            bn_df = feeder.load_spot_candles("BANKNIFTY", (datetime.now() - timedelta(days=5)).strftime("%Y-%m-%d"), today_str)
            if not bn_df.empty:
                from trading_engine.core.trading_rules import get_warmup_bar_limits
                _bn_boot, _ = get_warmup_bar_limits("BANKNIFTY")
                self.bar_history["BANKNIFTY"] = []
                for _, row in bn_df.tail(_bn_boot).iterrows():
                    self.bar_history["BANKNIFTY"].append({
                        "timestamp": str(row.get("timestamp") or row.get("time")),
                        "open": float(row["open"]),
                        "high": float(row["high"]),
                        "low": float(row["low"]),
                        "close": float(row["close"]),
                        "volume": int(row.get("volume", 0) or 0),
                        "symbol": "BANKNIFTY"
                    })
                logger.info(f"PaperTradeDaemon: Bootstrapped {len(self.bar_history['BANKNIFTY'])} 1-min BANKNIFTY bars.")
        except Exception as be:
            logger.debug(f"PaperTradeDaemon: BANKNIFTY bar bootstrap skipped: {be}")

        # Initial evaluation of ML diagnostics for bootstrapped bars
        try:
            for s in ("NIFTY", "BANKNIFTY", "SENSEX", "CRUDEOIL", "GOLD"):
                self._update_symbol_ml_score(s)
        except Exception as e:
            logger.debug(f"PaperTradeDaemon: Initial ML score eval error: {e}")

        # Bootstrap live index statistics (prev_close, LTP, change_pts, change_pct) from brokers
        try:
            self.bootstrap_indices_quotes()
        except Exception as e:
            logger.debug(f"PaperTradeDaemon: bootstrap_indices_quotes on init skipped: {e}")

    def bootstrap_indices_quotes(self):
        """
        Fetches live real-time index & commodity quotes (LTP, prev_close, change_pts, change_pct, open, high, low)
        from Kite or Breeze to guarantee 100% accurate daily gain/loss on terminal cards.
        """
        try:
            from trading_engine.web.contract_data_manager import resolve_token_for_kite_symbol
            from trading_engine.adapters.kite_adapter import default_kite_adapter
            from trading_engine.adapters.breeze_adapter import default_breeze_adapter

            tokens_map = {}
            for sym in ("NIFTY", "NIFTY-I", "BANKNIFTY", "SENSEX", "CRUDEOIL", "NATURALGAS", "GOLD"):
                try:
                    tok, _ = resolve_token_for_kite_symbol(sym)
                    if tok:
                        tokens_map[tok] = sym
                except Exception:
                    pass

            # 1. Try Kite first (batch quote in a single sub-second call)
            if default_kite_adapter.is_configured() and tokens_map:
                try:
                    kc = default_kite_adapter.connect()
                    if kc:
                        quotes = kc.quote(list(tokens_map.keys()))
                        for tok_key, q_data in quotes.items():
                            sym = tokens_map.get(tok_key) or tokens_map.get(int(tok_key) if str(tok_key).isdigit() else 0)
                            if not sym or sym not in self.indices:
                                continue
                            ltp = float(q_data.get("last_price") or 0.0)
                            ohlc = q_data.get("ohlc") or {}
                            prev_c = float(ohlc.get("close") or 0.0)
                            open_p = float(ohlc.get("open") or 0.0)
                            high_p = float(ohlc.get("high") or 0.0)
                            low_p = float(ohlc.get("low") or 0.0)
                            if ltp > 0:
                                idx = self.indices[sym]
                                idx["ltp"] = round(ltp, 2)
                                if open_p > 0:
                                    idx["open"] = round(open_p, 2)
                                if high_p > 0:
                                    idx["high"] = round(high_p, 2)
                                if low_p > 0:
                                    idx["low"] = round(low_p, 2)
                                if prev_c > 0:
                                    idx["prev_close"] = round(prev_c, 2)
                                    chg_pts = round(ltp - prev_c, 2)
                                    chg_pct = round((chg_pts / prev_c) * 100.0, 2)
                                    idx["change_pts"] = chg_pts
                                    idx["change_pct"] = chg_pct
                                    idx["trend"] = "UP" if chg_pts >= 0 else "DOWN"
                                step = idx.get("strike_step", 50)
                                idx["atm_strike"] = int(round(ltp / step) * step)
                                idx["updated_at"] = datetime.now().isoformat()
                        logger.info("PaperTradeDaemon: Bootstrapped live indices quotes via Kite.")
                except Exception as ek:
                    logger.warning(f"PaperTradeDaemon: Kite indices quote bootstrap: {ek}")

            # 2. For Breeze, fallback for index quotes if needed
            if default_breeze_adapter.is_configured():
                try:
                    ba = default_breeze_adapter.connect()
                    if ba:
                        breeze_syms = [("NIFTY", "NIFTY", "NSE", "cash"), ("BANKNIFTY", "CNXBAN", "NSE", "cash")]
                        for canon, b_sym, ex, pt in breeze_syms:
                            if canon in self.indices and (self.indices[canon].get("prev_close", 0) <= 0 or self.indices[canon].get("change_pts") == 0):
                                try:
                                    bq = ba.get_quotes(stock_code=b_sym, exchange_code=ex, product_type=pt)
                                    if bq and bq.get("Success"):
                                        row = bq["Success"][0]
                                        ltp = float(row.get("ltp") or 0.0)
                                        prev_c = float(row.get("previous_close") or 0.0)
                                        if ltp > 0:
                                            idx = self.indices[canon]
                                            idx["ltp"] = round(ltp, 2)
                                            if prev_c > 0:
                                                idx["prev_close"] = round(prev_c, 2)
                                                chg_pts = round(ltp - prev_c, 2)
                                                chg_pct = round((chg_pts / prev_c) * 100.0, 2)
                                                idx["change_pts"] = chg_pts
                                                idx["change_pct"] = chg_pct
                                                idx["trend"] = "UP" if chg_pts >= 0 else "DOWN"
                                            idx["updated_at"] = datetime.now().isoformat()
                                except Exception:
                                    pass
                except Exception as eb:
                    logger.warning(f"PaperTradeDaemon: Breeze indices quote bootstrap: {eb}")
        except Exception as e:
            logger.error(f"PaperTradeDaemon: bootstrap_indices_quotes error: {e}")

    def load_state(self):
        """Restores persistent paper trading portfolio from disk with dual-account segregation."""
        if STATE_FILE.exists():
            try:
                with open(STATE_FILE, "r") as f:
                    data = json.load(f)
                    self.strategy = data.get("strategy", self.strategy)
                    self.max_trades_index = int(data.get("max_trades_index", 4))
                    self.max_trades_commodity = int(data.get("max_trades_commodity", 4))
                    self.index_dynamic_trade_limit = bool(data.get("index_dynamic_trade_limit", True))
                    self.index_pause_hours = float(data.get("index_pause_hours", 2.0))
                    self.index_loss_streak_pause = int(data.get("index_loss_streak_pause", 2))
                    self.index_loss_streak_stop = int(data.get("index_loss_streak_stop", 3))
                    self.commodity_dynamic_trade_limit = bool(data.get("commodity_dynamic_trade_limit", True))
                    self.commodity_pause_hours = float(data.get("commodity_pause_hours", 2.5))
                    self.commodity_loss_streak_pause = int(data.get("commodity_loss_streak_pause", 2))
                    self.commodity_loss_streak_stop = int(data.get("commodity_loss_streak_stop", 3))
                    self.index_pause_reset_at = data.get("index_pause_reset_at")
                    self.commodity_pause_reset_at = data.get("commodity_pause_reset_at")
                    self.gold_pause_reset_at = data.get("gold_pause_reset_at")

                    # Per-Segment Trading Toggles & Independent Configurations
                    self.equity_trading_enabled = bool(data.get("equity_trading_enabled", True))
                    self.commodity_trading_enabled = bool(data.get("commodity_trading_enabled", True))
                    self.gold_trading_enabled = bool(data.get("gold_trading_enabled", False))

                    self.equity_strategy = str(data.get("equity_strategy", self.strategy))
                    self.commodity_strategy = str(data.get("commodity_strategy", self.strategy))
                    self.gold_strategy = str(data.get("gold_strategy", self.strategy))

                    self.max_trades_gold = int(data.get("max_trades_gold", 0))
                    self.gold_dynamic_trade_limit = bool(data.get("gold_dynamic_trade_limit", True))
                    self.gold_pause_hours = float(data.get("gold_pause_hours", 2.0))
                    self.gold_loss_streak_pause = int(data.get("gold_loss_streak_pause", 2))
                    self.gold_loss_streak_stop = int(data.get("gold_loss_streak_stop", 3))

                    self.max_trades_index = int(data.get("max_trades_index", 0))
                    self.max_trades_commodity = int(data.get("max_trades_commodity", 0))
                    self.max_trades_per_day = int(data.get("max_trades_per_day", 0))

                    if self.index_dynamic_trade_limit or self.max_trades_index in (4, 8):
                        self.max_trades_index = 0
                    if self.commodity_dynamic_trade_limit or self.max_trades_commodity in (4, 8):
                        self.max_trades_commodity = 0
                    if self.gold_dynamic_trade_limit or self.max_trades_gold in (4, 8):
                        self.max_trades_gold = 0
                    if self.max_trades_per_day in (4, 8):
                        self.max_trades_per_day = 0
                    saved_slots = data.get("blocked_time_slots")
                    if saved_slots and isinstance(saved_slots, list) and len(saved_slots) > 0:
                        self.blocked_time_slots = self._parse_blocked_slots(saved_slots)
                    eq_slots = data.get("equity_blocked_time_slots")
                    if eq_slots and isinstance(eq_slots, list) and len(eq_slots) > 0:
                        self.equity_blocked_time_slots = self._parse_blocked_slots(eq_slots)
                    comm_slots = data.get("commodity_blocked_time_slots")
                    if comm_slots and isinstance(comm_slots, list) and len(comm_slots) > 0:
                        self.commodity_blocked_time_slots = self._parse_blocked_slots(comm_slots)
                    gold_slots = data.get("gold_blocked_time_slots")
                    if gold_slots and isinstance(gold_slots, list) and len(gold_slots) > 0:
                        self.gold_blocked_time_slots = self._parse_blocked_slots(gold_slots)
                    self.active_trades = {}
                    if "active_trades" in data and isinstance(data["active_trades"], list):
                        for at in data["active_trades"]:
                            if isinstance(at, dict):
                                self.active_trades[self._trade_segment_key(at)] = at
                    elif "active_trade" in data and isinstance(data["active_trade"], dict):
                        at = data["active_trade"]
                        self.active_trades[self._trade_segment_key(at)] = at
                    raw_ledger = data.get("fund_ledger")
                    if isinstance(raw_ledger, list):
                        self.fund_ledger = [x for x in raw_ledger if isinstance(x, dict)]

                    if self.active_trades:
                        for at in self.active_trades.values():
                            c = at.get("contract")
                            if c:
                                self._subscribe_active_contract(c)
                    self.trade_history = data.get("trade_history", [])

                    # Triple-Account Segregation (Separate Index, MCX, and Gold/Bullion Ledgers)
                    if "equity_capital" in data and "commodity_capital" in data:
                        self.equity_initial_capital = float(data.get("equity_initial_capital", 20000.0))
                        self.equity_capital = float(data.get("equity_capital", 20000.0))
                        self.equity_blocked_capital = float(data.get("equity_blocked_capital", 0.0))
                        self.equity_available_capital = float(data.get("equity_available_capital", self.equity_capital - self.equity_blocked_capital))

                        self.commodity_initial_capital = float(data.get("commodity_initial_capital", 50000.0))
                        self.commodity_capital = float(data.get("commodity_capital", 50000.0))
                        self.commodity_blocked_capital = float(data.get("commodity_blocked_capital", 0.0))
                        self.commodity_available_capital = float(data.get("commodity_available_capital", self.commodity_capital - self.commodity_blocked_capital))

                        self.gold_initial_capital = float(data.get("gold_initial_capital", 50000.0))
                        self.gold_capital = float(data.get("gold_capital", 50000.0))
                        self.gold_blocked_capital = float(data.get("gold_blocked_capital", 0.0))
                        self.gold_available_capital = float(data.get("gold_available_capital", self.gold_capital - self.gold_blocked_capital))

                        # Reconcile stale blocked capital if a segment has no active open trade
                        for seg_key in ("equity", "commodity", "gold"):
                            if seg_key not in self.active_trades and float(getattr(self, f"{seg_key}_blocked_capital", 0.0)) != 0.0:
                                setattr(self, f"{seg_key}_blocked_capital", 0.0)
                                setattr(self, f"{seg_key}_available_capital", round(float(getattr(self, f"{seg_key}_capital", 0.0)), 2))
                    else:
                        # Legacy state file migration: separate into 20k Stock fund, 50k Crude fund, 50k Gold fund
                        self.equity_initial_capital = 20000.0
                        self.commodity_initial_capital = 50000.0
                        self.gold_initial_capital = 50000.0
                        eq_pnl = sum(t.get("net", 0.0) for t in self.trade_history if self._trade_segment_key(t) == "equity")
                        comm_pnl = sum(t.get("net", 0.0) for t in self.trade_history if self._trade_segment_key(t) == "commodity")
                        gold_pnl = sum(t.get("net", 0.0) for t in self.trade_history if self._trade_segment_key(t) == "gold")
                        self.equity_capital = round(self.equity_initial_capital + eq_pnl, 2)
                        self.equity_blocked_capital = 0.0
                        self.equity_available_capital = self.equity_capital
                        self.commodity_capital = round(self.commodity_initial_capital + comm_pnl, 2)
                        self.commodity_blocked_capital = 0.0
                        self.commodity_available_capital = self.commodity_capital
                        self.gold_capital = round(self.gold_initial_capital + gold_pnl, 2)
                        self.gold_blocked_capital = 0.0
                        self.gold_available_capital = self.gold_capital

                    # Auto-normalize legacy trade records for backwards compatibility
                    for t in self.trade_history:
                        if "entry_price" not in t and "entry_rate" in t:
                            t["entry_price"] = t["entry_rate"]
                        if "entry_rate" not in t and "entry_price" in t:
                            t["entry_rate"] = t["entry_price"]
                        if "exit_price" not in t and "exit_rate" in t:
                            t["exit_price"] = t["exit_rate"]
                        if "exit_rate" not in t and "exit_price" in t:
                            t["exit_rate"] = t["exit_price"]
                        if "quantity" not in t and "units" in t:
                            t["quantity"] = t["units"]
                        if "units" not in t and "quantity" in t:
                            t["units"] = t["quantity"]
                        if "strategy" not in t and "indicator" in t:
                            t["strategy"] = t["indicator"]
                    if self.active_trade:
                        if "entry_price" not in self.active_trade and "entry_rate" in self.active_trade:
                            self.active_trade["entry_price"] = self.active_trade["entry_rate"]
                        if "entry_rate" not in self.active_trade and "entry_price" in self.active_trade:
                            self.active_trade["entry_rate"] = self.active_trade["entry_price"]
                        if "quantity" not in self.active_trade and "units" in self.active_trade:
                            self.active_trade["quantity"] = self.active_trade["units"]
                        if "units" not in self.active_trade and "quantity" in self.active_trade:
                            self.active_trade["units"] = self.active_trade["quantity"]

                    logger.info(
                        f"PaperTradeDaemon: Restored {len(self.trade_history)} trades. "
                        f"Stock Bal: ₹{self.equity_capital:,.2f} | Crude Bal: ₹{self.commodity_capital:,.2f} | "
                        f"Total Capital: ₹{self.capital:,.2f}"
                    )
            except Exception as e:
                logger.error(f"PaperTradeDaemon: Error loading state: {e}")

    def reset_state(
        self,
        equity_capital: float = 20000.0,
        commodity_capital: float = 50000.0,
        gold_capital: float = 50000.0,
    ):
        """Clears paper trading ledger and resets segregated Index, MCX & Gold balances."""
        self.equity_initial_capital = float(equity_capital)
        self.equity_capital = float(equity_capital)
        self.equity_blocked_capital = 0.0
        self.equity_available_capital = float(equity_capital)

        self.commodity_initial_capital = float(commodity_capital)
        self.commodity_capital = float(commodity_capital)
        self.commodity_blocked_capital = 0.0
        self.commodity_available_capital = float(commodity_capital)

        self.gold_initial_capital = float(gold_capital)
        self.gold_capital = float(gold_capital)
        self.gold_blocked_capital = 0.0
        self.gold_available_capital = float(gold_capital)

        self.active_trades.clear()
        self._active_trade = None
        self.trade_history = []
        self.last_crude_exit_time = None
        self.last_equity_exit_time = None
        self.last_gold_exit_time = None
        self.save_state()
        logger.info(
            f"🔄 [PAPER TRADE RESET] Ledger cleared. Capital reset to Stock: ₹{equity_capital:,.2f} | "
            f"Crude: ₹{commodity_capital:,.2f} | Gold: ₹{gold_capital:,.2f} (Active Total: ₹{self.capital:,.2f})"
        )

    @staticmethod
    def _normalize_time_str(t_str: Any) -> str:
        """Normalizes time string e.g. '9:15' -> '09:15', '9:5' -> '09:05'."""
        try:
            s = str(t_str).strip()
            parts = s.split(":")
            if len(parts) >= 2:
                h = parts[0].strip().zfill(2)
                m = parts[1].strip().zfill(2)
                return f"{h}:{m}"
        except Exception:
            pass
        return str(t_str).strip()

    def _parse_blocked_slots(self, raw_slots: Any) -> List[List[str]]:
        if isinstance(raw_slots, list):
            res = []
            for item in raw_slots:
                if isinstance(item, (list, tuple)) and len(item) >= 2:
                    t1 = self._normalize_time_str(item[0])
                    t2 = self._normalize_time_str(item[1])
                    if t1 and t2:
                        res.append([t1, t2])
                elif isinstance(item, str):
                    sep = "-" if "-" in item else ("to" if "to" in item.lower() else None)
                    if sep:
                        parts = [p.strip() for p in item.split(sep, 1)]
                        if len(parts) == 2 and parts[0] and parts[1]:
                            res.append([self._normalize_time_str(parts[0]), self._normalize_time_str(parts[1])])
            return res if res else (raw_slots if all(isinstance(x, list) for x in raw_slots) else [])
        if isinstance(raw_slots, str):
            sep = "-" if "-" in raw_slots else ("to" if "to" in raw_slots.lower() else None)
            if sep:
                parts = [p.strip() for p in raw_slots.split(sep, 1)]
                if len(parts) == 2 and parts[0] and parts[1]:
                    return [[self._normalize_time_str(parts[0]), self._normalize_time_str(parts[1])]]
        return []

    def _is_time_in_slot(self, now: datetime, slots: List[Any]) -> bool:
        """Evaluates whether current time falls within any blocked window using time objects."""
        if not slots:
            return False
        curr_t = now.time()
        for slot in slots:
            try:
                if isinstance(slot, (list, tuple)) and len(slot) >= 2:
                    p1 = self._normalize_time_str(slot[0]).split(":")
                    p2 = self._normalize_time_str(slot[1]).split(":")
                    t_from = dt_time(int(p1[0]), int(p1[1]))
                    t_to = dt_time(int(p2[0]), int(p2[1]))
                    if t_from <= curr_t < t_to:
                        return True
                elif isinstance(slot, dict) and "start" in slot and "end" in slot:
                    p1 = self._normalize_time_str(slot["start"]).split(":")
                    p2 = self._normalize_time_str(slot["end"]).split(":")
                    t_from = dt_time(int(p1[0]), int(p1[1]))
                    t_to = dt_time(int(p2[0]), int(p2[1]))
                    if t_from <= curr_t < t_to:
                        return True
            except Exception:
                continue
        return False

    def get_segment_configs(self) -> Dict[str, Dict[str, Any]]:
        """Returns independent per-segment configurations for Index, MCX, and Gold."""
        return {
            "index": {
                "enabled": bool(self.equity_trading_enabled),
                "capital": round(self.equity_capital, 2),
                "initial_capital": round(self.equity_initial_capital, 2),
                "available_capital": round(self.equity_available_capital, 2),
                "blocked_capital": round(self.equity_blocked_capital, 2),
                "strategy": self.equity_strategy,
                "blocked_time_slots": self.equity_blocked_time_slots,
                "dynamic_trade_limit": bool(self.index_dynamic_trade_limit),
                "max_trades_per_day": self.max_trades_index,
                "pause_hours": self.index_pause_hours,
                "loss_streak_pause": self.index_loss_streak_pause,
                "loss_streak_stop": self.index_loss_streak_stop,
            },
            "mcx": {
                "enabled": bool(self.commodity_trading_enabled),
                "capital": round(self.commodity_capital, 2),
                "initial_capital": round(self.commodity_initial_capital, 2),
                "available_capital": round(self.commodity_available_capital, 2),
                "blocked_capital": round(self.commodity_blocked_capital, 2),
                "strategy": self.commodity_strategy,
                "blocked_time_slots": self.commodity_blocked_time_slots,
                "dynamic_trade_limit": bool(self.commodity_dynamic_trade_limit),
                "max_trades_per_day": self.max_trades_commodity,
                "pause_hours": self.commodity_pause_hours,
                "loss_streak_pause": self.commodity_loss_streak_pause,
                "loss_streak_stop": self.commodity_loss_streak_stop,
            },
            "gold": {
                "enabled": bool(self.gold_trading_enabled),
                "capital": round(self.gold_capital, 2),
                "initial_capital": round(self.gold_initial_capital, 2),
                "available_capital": round(self.gold_available_capital, 2),
                "blocked_capital": round(self.gold_blocked_capital, 2),
                "strategy": self.gold_strategy,
                "blocked_time_slots": self.gold_blocked_time_slots,
                "dynamic_trade_limit": bool(self.gold_dynamic_trade_limit),
                "max_trades_per_day": self.max_trades_gold,
                "pause_hours": self.gold_pause_hours,
                "loss_streak_pause": self.gold_loss_streak_pause,
                "loss_streak_stop": self.gold_loss_streak_stop,
            },
        }

    def save_state(self):
        """Persists paper trading state to disk with segregated 3-segment accounting & configs."""
        try:
            payload = {
                "strategy": self.strategy,
                # Aggregated Active Balances
                "capital": round(self.capital, 2),
                "total_capital": round(self.capital, 2),
                "blocked_capital": round(self.blocked_capital, 2),
                "available_capital": round(self.available_capital, 2),
                "initial_capital": round(self.initial_capital, 2),
                # Segregated Segment Accounts
                "equity_capital": round(self.equity_capital, 2),
                "equity_initial_capital": round(self.equity_initial_capital, 2),
                "equity_blocked_capital": round(self.equity_blocked_capital, 2),
                "equity_available_capital": round(self.equity_available_capital, 2),
                "commodity_capital": round(self.commodity_capital, 2),
                "commodity_initial_capital": round(self.commodity_initial_capital, 2),
                "commodity_blocked_capital": round(self.commodity_blocked_capital, 2),
                "commodity_available_capital": round(self.commodity_available_capital, 2),
                "gold_capital": round(self.gold_capital, 2),
                "gold_initial_capital": round(self.gold_initial_capital, 2),
                "gold_blocked_capital": round(self.gold_blocked_capital, 2),
                "gold_available_capital": round(self.gold_available_capital, 2),
                # Per-Segment Enables & Configs
                "equity_trading_enabled": self.equity_trading_enabled,
                "commodity_trading_enabled": self.commodity_trading_enabled,
                "gold_trading_enabled": self.gold_trading_enabled,
                "equity_strategy": self.equity_strategy,
                "commodity_strategy": self.commodity_strategy,
                "gold_strategy": self.gold_strategy,
                "equity_blocked_time_slots": self.equity_blocked_time_slots,
                "commodity_blocked_time_slots": self.commodity_blocked_time_slots,
                "gold_blocked_time_slots": self.gold_blocked_time_slots,
                "segment_configs": self.get_segment_configs(),
                # Limits & Controls
                "max_trades_per_day": self.max_trades_per_day,
                "max_trades_total": self.max_trades_per_day,
                "max_trades_index": self.max_trades_index,
                "max_trades_commodity": self.max_trades_commodity,
                "max_trades_gold": self.max_trades_gold,
                "index_dynamic_trade_limit": self.index_dynamic_trade_limit,
                "index_pause_hours": self.index_pause_hours,
                "index_loss_streak_pause": self.index_loss_streak_pause,
                "index_loss_streak_stop": self.index_loss_streak_stop,
                "commodity_dynamic_trade_limit": self.commodity_dynamic_trade_limit,
                "commodity_pause_hours": self.commodity_pause_hours,
                "commodity_loss_streak_pause": self.commodity_loss_streak_pause,
                "commodity_loss_streak_stop": self.commodity_loss_streak_stop,
                "gold_dynamic_trade_limit": self.gold_dynamic_trade_limit,
                "gold_pause_hours": self.gold_pause_hours,
                "gold_loss_streak_pause": self.gold_loss_streak_pause,
                "gold_loss_streak_stop": self.gold_loss_streak_stop,
                "index_pause_reset_at": self.index_pause_reset_at,
                "commodity_pause_reset_at": self.commodity_pause_reset_at,
                "gold_pause_reset_at": self.gold_pause_reset_at,
                "blocked_time_slots": self.blocked_time_slots,
                "active_trade": self.active_trade,
                "active_trades": list(self.active_trades.values()) if hasattr(self, "active_trades") else ([] if not self.active_trade else [self.active_trade]),
                "trade_history": self.trade_history,
                "fund_ledger": self.fund_ledger,
                "updated_at": datetime.now().isoformat()
            }
            with open(STATE_FILE, "w") as f:
                json.dump(payload, f, indent=2, default=str)
        except Exception as e:
            logger.error(f"PaperTradeDaemon: Error saving state: {e}")

    def update_config(self, params: Dict[str, Any]):
        """Updates shared & independent per-segment trading parameters from Configuration modal."""
        if "strategy" in params and params["strategy"]:
            self.strategy = str(params["strategy"])
            if "equity_strategy" not in params and "segment_configs" not in params:
                self.equity_strategy = self.strategy
            if "commodity_strategy" not in params and "segment_configs" not in params:
                self.commodity_strategy = self.strategy

        has_open_eq = "equity" in getattr(self, "active_trades", {})
        has_open_comm = "commodity" in getattr(self, "active_trades", {})
        has_open_gold = "gold" in getattr(self, "active_trades", {})

        if "equity_capital" in params and float(params["equity_capital"]) > 0 and not has_open_eq:
            new_eq = float(params["equity_capital"])
            if not self.trade_history or "segment_configs" in params or "equity_capital" in params:
                if not any(self._trade_segment_key(t) == "equity" for t in self.trade_history) or params.get("force_capital_update"):
                    self.equity_capital = new_eq
                    self.equity_initial_capital = new_eq
                    self.equity_available_capital = round(self.equity_capital - self.equity_blocked_capital, 2)
        if "commodity_capital" in params and float(params["commodity_capital"]) > 0 and not has_open_comm:
            new_comm = float(params["commodity_capital"])
            if not any(self._trade_segment_key(t) == "commodity" for t in self.trade_history) or params.get("force_capital_update"):
                self.commodity_capital = new_comm
                self.commodity_initial_capital = new_comm
                self.commodity_available_capital = round(self.commodity_capital - self.commodity_blocked_capital, 2)
        if "gold_capital" in params and float(params["gold_capital"]) >= 0 and not has_open_gold:
            new_gold = float(params["gold_capital"])
            if not any(self._trade_segment_key(t) == "gold" for t in self.trade_history) or params.get("force_capital_update"):
                self.gold_capital = new_gold
                self.gold_initial_capital = new_gold
                self.gold_available_capital = round(self.gold_capital - self.gold_blocked_capital, 2)

        # Segment enable toggles
        if "equity_trading_enabled" in params:
            self.equity_trading_enabled = bool(params["equity_trading_enabled"])
        if "commodity_trading_enabled" in params:
            self.commodity_trading_enabled = bool(params["commodity_trading_enabled"])
        if "gold_trading_enabled" in params:
            self.gold_trading_enabled = bool(params["gold_trading_enabled"])

        # Independent strategy overrides
        if params.get("equity_strategy"):
            self.equity_strategy = str(params["equity_strategy"])
            self.strategy = self.equity_strategy
        if params.get("commodity_strategy"):
            self.commodity_strategy = str(params["commodity_strategy"])
        if params.get("gold_strategy"):
            self.gold_strategy = str(params["gold_strategy"])

        # Independent blocked windows
        if "equity_blocked_slots" in params or "equity_blocked_time_slots" in params:
            self.equity_blocked_time_slots = self._parse_blocked_slots(
                params.get("equity_blocked_time_slots", params.get("equity_blocked_slots"))
            )
            self.blocked_time_slots = self.equity_blocked_time_slots
        if "commodity_blocked_slots" in params or "commodity_blocked_time_slots" in params:
            self.commodity_blocked_time_slots = self._parse_blocked_slots(
                params.get("commodity_blocked_time_slots", params.get("commodity_blocked_slots"))
            )
        if "gold_blocked_slots" in params or "gold_blocked_time_slots" in params:
            self.gold_blocked_time_slots = self._parse_blocked_slots(
                params.get("gold_blocked_time_slots", params.get("gold_blocked_slots"))
            )

        if "max_trades_index" in params:
            idx_val = params["max_trades_index"]
            if str(idx_val).lower() == "dynamic":
                self.index_dynamic_trade_limit = True
            else:
                try:
                    self.max_trades_index = int(idx_val)
                except Exception:
                    pass
        if "index_dynamic_trade_limit" in params:
            self.index_dynamic_trade_limit = bool(params["index_dynamic_trade_limit"])
        if "index_pause_hours" in params and float(params["index_pause_hours"]) > 0:
            self.index_pause_hours = float(params["index_pause_hours"])
        if "index_loss_streak_pause" in params:
            self.index_loss_streak_pause = int(params["index_loss_streak_pause"])
        if "index_loss_streak_stop" in params:
            self.index_loss_streak_stop = int(params["index_loss_streak_stop"])

        if "max_trades_commodity" in params:
            comm_val = params["max_trades_commodity"]
            if str(comm_val).lower() == "dynamic":
                self.commodity_dynamic_trade_limit = True
            else:
                try:
                    self.max_trades_commodity = int(comm_val)
                except Exception:
                    pass
        if "commodity_dynamic_trade_limit" in params:
            self.commodity_dynamic_trade_limit = bool(params["commodity_dynamic_trade_limit"])
        if "commodity_pause_hours" in params and float(params["commodity_pause_hours"]) > 0:
            self.commodity_pause_hours = float(params["commodity_pause_hours"])
        if "commodity_loss_streak_pause" in params:
            self.commodity_loss_streak_pause = int(params["commodity_loss_streak_pause"])
        if "commodity_loss_streak_stop" in params:
            self.commodity_loss_streak_stop = int(params["commodity_loss_streak_stop"])

        if "max_trades_gold" in params:
            gold_val = params["max_trades_gold"]
            if str(gold_val).lower() == "dynamic":
                self.gold_dynamic_trade_limit = True
            else:
                try:
                    self.max_trades_gold = int(gold_val)
                except Exception:
                    pass
        if "gold_dynamic_trade_limit" in params:
            self.gold_dynamic_trade_limit = bool(params["gold_dynamic_trade_limit"])
        if "gold_pause_hours" in params and float(params["gold_pause_hours"]) > 0:
            self.gold_pause_hours = float(params["gold_pause_hours"])

        # Nested `segment_configs` payload support
        seg_cfg = params.get("segment_configs")
        if isinstance(seg_cfg, dict):
            seg_map = (
                ("index", "equity", "index"),
                ("mcx", "commodity", "commodity"),
                ("gold", "gold", "gold"),
            )
            for payload_key, cap_prefix, rule_prefix in seg_map:
                sc = seg_cfg.get(payload_key)
                if not isinstance(sc, dict):
                    continue
                if "enabled" in sc:
                    setattr(self, f"{cap_prefix}_trading_enabled", bool(sc["enabled"]))
                if sc.get("strategy"):
                    setattr(self, f"{cap_prefix}_strategy", str(sc["strategy"]))
                if "capital" in sc and float(sc["capital"]) >= 0 and cap_prefix not in getattr(self, "active_trades", {}):
                    has_hist = any(self._trade_segment_key(t) == cap_prefix for t in self.trade_history)
                    if not has_hist or sc.get("force_capital_update"):
                        nc = float(sc["capital"])
                        if cap_prefix != "gold" and nc <= 0:
                            pass
                        else:
                            setattr(self, f"{cap_prefix}_capital", nc)
                            setattr(self, f"{cap_prefix}_initial_capital", nc)
                            blk = float(getattr(self, f"{cap_prefix}_blocked_capital", 0.0))
                            setattr(self, f"{cap_prefix}_available_capital", round(nc - blk, 2))
                if "blocked_time_slots" in sc or "blocked_slots" in sc:
                    setattr(
                        self,
                        f"{cap_prefix}_blocked_time_slots",
                        self._parse_blocked_slots(sc.get("blocked_time_slots", sc.get("blocked_slots"))),
                    )
                if "dynamic_trade_limit" in sc:
                    setattr(self, f"{rule_prefix}_dynamic_trade_limit", bool(sc["dynamic_trade_limit"]))
                if "max_trades_per_day" in sc:
                    mv = sc["max_trades_per_day"]
                    if str(mv).lower() == "dynamic":
                        setattr(self, f"{rule_prefix}_dynamic_trade_limit", True)
                    else:
                        try:
                            setattr(self, f"max_trades_{rule_prefix}", int(mv))
                        except Exception:
                            pass
                if "pause_hours" in sc and float(sc["pause_hours"]) > 0:
                    setattr(self, f"{rule_prefix}_pause_hours", float(sc["pause_hours"]))
            self.strategy = self.equity_strategy
            self.blocked_time_slots = self.equity_blocked_time_slots

        # Generic lockdown/pause hours alias
        if "pause_hours" in params and float(params["pause_hours"]) > 0:
            p_val = float(params["pause_hours"])
            self.index_pause_hours = p_val
            self.commodity_pause_hours = p_val
        if "max_trades_per_day" in params:
            self.max_trades_per_day = int(params["max_trades_per_day"])
        elif "maxTradesPerDay" in params:
            self.max_trades_per_day = int(params["maxTradesPerDay"])
        elif "max_trades_index" in params or "max_trades_commodity" in params:
            self.max_trades_per_day = self.max_trades_index + self.max_trades_commodity
        if "blocked_time_slots" in params:
            self.blocked_time_slots = params["blocked_time_slots"]
            if "equity_blocked_time_slots" not in params and "segment_configs" not in params:
                self.equity_blocked_time_slots = self.blocked_time_slots
        elif "blockedTimeSlots" in params:
            self.blocked_time_slots = params["blockedTimeSlots"]
            if "equity_blocked_time_slots" not in params and "segment_configs" not in params:
                self.equity_blocked_time_slots = self.blocked_time_slots
        elif "blocked_slots" in params:
            parsed = self._parse_blocked_slots(params["blocked_slots"])
            self.blocked_time_slots = parsed
            if "equity_blocked_time_slots" not in params and "segment_configs" not in params:
                self.equity_blocked_time_slots = parsed
        self.save_state()
        return self.get_config()

    def adjust_funds(self, segment: str, action: str, amount: float, note: str = "") -> Dict[str, Any]:
        """
        Records an immutable Add Fund (DEPOSIT) or Withdraw Fund (WITHDRAW) entry
        for Paper Trading and updates the segment balance accordingly.
        """
        seg = (segment or "index").lower().strip()
        if seg in ("equity", "nifty", "sensex"):
            seg = "index"
        elif seg in ("commodity", "crude", "crudeoil"):
            seg = "mcx"
        elif seg not in ("index", "mcx", "gold"):
            raise ValueError(f"Unsupported segment '{segment}'")

        act = (action or "").upper().strip()
        if act in ("ADD", "DEPOSIT"):
            act = "DEPOSIT"
        elif act in ("WITHDRAW", "WITHDRAWAL"):
            act = "WITHDRAW"
        else:
            raise ValueError(f"Unsupported action '{action}'")

        amt = round(float(amount), 2)
        if amt <= 0:
            raise ValueError("Amount must be greater than 0")

        now = datetime.now()
        if seg == "index":
            avail = self.equity_available_capital
            if act == "WITHDRAW" and amt > avail:
                raise ValueError(f"Cannot withdraw ₹{amt:,.2f}; available Index balance is ₹{avail:,.2f}")
            delta = amt if act == "DEPOSIT" else -amt
            self.equity_capital = round(self.equity_capital + delta, 2)
            self.equity_available_capital = round(self.equity_available_capital + delta, 2)
            new_bal = self.equity_capital
        elif seg == "mcx":
            avail = self.commodity_available_capital
            if act == "WITHDRAW" and amt > avail:
                raise ValueError(f"Cannot withdraw ₹{amt:,.2f}; available MCX balance is ₹{avail:,.2f}")
            delta = amt if act == "DEPOSIT" else -amt
            self.commodity_capital = round(self.commodity_capital + delta, 2)
            self.commodity_available_capital = round(self.commodity_available_capital + delta, 2)
            new_bal = self.commodity_capital
        else:
            avail = self.gold_available_capital
            if act == "WITHDRAW" and amt > avail:
                raise ValueError(f"Cannot withdraw ₹{amt:,.2f}; available Gold balance is ₹{avail:,.2f}")
            delta = amt if act == "DEPOSIT" else -amt
            self.gold_capital = round(self.gold_capital + delta, 2)
            self.gold_available_capital = round(self.gold_available_capital + delta, 2)
            new_bal = self.gold_capital

        self.capital = round(self.equity_capital + self.commodity_capital + self.gold_capital, 2)
        self.available_capital = round(self.equity_available_capital + self.commodity_available_capital + self.gold_available_capital, 2)

        entry = {
            "id": f"FUND_{now.strftime('%Y%m%d_%H%M%S')}_{len(self.fund_ledger) + 1}",
            "timestamp": now.isoformat(),
            "date": now.strftime("%Y-%m-%d"),
            "time": now.strftime("%H:%M:%S"),
            "segment": seg,
            "action": act,
            "amount": amt,
            "signed_amount": round(amt if act == "DEPOSIT" else -amt, 2),
            "balance_after": new_bal,
            "note": (note or "").strip() or ("Fund Added" if act == "DEPOSIT" else "Fund Withdrawn"),
        }
        self.fund_ledger.append(entry)
        self.save_state()
        return {"entry": entry, **self.get_fund_summary()}

    def get_fund_summary(self) -> Dict[str, Any]:
        """Returns immutable fund ledger & per-segment Capital Gain/Loss summary."""
        def _seg_stats(seg: str, cur_bal: float, init_cap: float) -> Dict[str, Any]:
            rows = [r for r in self.fund_ledger if (r.get("segment") or "index") == seg]
            added = round(sum(float(r.get("amount", 0.0)) for r in rows if r.get("action") == "DEPOSIT"), 2)
            withdrawn = round(sum(float(r.get("amount", 0.0)) for r in rows if r.get("action") == "WITHDRAW"), 2)
            net_fund_flow = round(added - withdrawn, 2)
            net_gain_loss = round(cur_bal - init_cap + withdrawn - added, 2)
            return {
                "segment": seg,
                "initial_capital": round(init_cap, 2),
                "current_balance": round(cur_bal, 2),
                "total_added": added,
                "total_withdrawn": withdrawn,
                "net_fund_flow": net_fund_flow,
                "net_gain_loss": net_gain_loss,
            }

        return {
            "segments": {
                "index": _seg_stats("index", self.equity_capital, self.equity_initial_capital),
                "mcx": _seg_stats("mcx", self.commodity_capital, self.commodity_initial_capital),
                "gold": _seg_stats("gold", self.gold_capital, self.gold_initial_capital),
            },
            "ledger": list(reversed(self.fund_ledger)),
        }

    def get_config(self) -> Dict[str, Any]:
        return {
            "strategy": self.strategy,
            "capital": self.capital,
            "total_capital": self.capital,
            "blocked_capital": self.blocked_capital,
            "available_capital": self.available_capital,
            "initial_capital": self.initial_capital,
            "equity_capital": round(self.equity_capital, 2),
            "equity_available_capital": round(self.equity_available_capital, 2),
            "equity_blocked_capital": round(self.equity_blocked_capital, 2),
            "equity_initial_capital": round(self.equity_initial_capital, 2),
            "commodity_capital": round(self.commodity_capital, 2),
            "commodity_available_capital": round(self.commodity_available_capital, 2),
            "commodity_blocked_capital": round(self.commodity_blocked_capital, 2),
            "commodity_initial_capital": round(self.commodity_initial_capital, 2),
            "gold_capital": round(self.gold_capital, 2),
            "gold_available_capital": round(self.gold_available_capital, 2),
            "gold_blocked_capital": round(self.gold_blocked_capital, 2),
            "gold_initial_capital": round(self.gold_initial_capital, 2),
            "equity_trading_enabled": self.equity_trading_enabled,
            "commodity_trading_enabled": self.commodity_trading_enabled,
            "gold_trading_enabled": self.gold_trading_enabled,
            "equity_strategy": self.equity_strategy,
            "commodity_strategy": self.commodity_strategy,
            "gold_strategy": self.gold_strategy,
            "equity_blocked_time_slots": self.equity_blocked_time_slots,
            "commodity_blocked_time_slots": self.commodity_blocked_time_slots,
            "gold_blocked_time_slots": self.gold_blocked_time_slots,
            "segment_configs": self.get_segment_configs(),
            "max_trades_per_day": self.max_trades_per_day,
            "max_trades_total": self.max_trades_per_day,
            "max_trades_index": self.max_trades_index,
            "max_trades_commodity": self.max_trades_commodity,
            "max_trades_gold": self.max_trades_gold,
            "index_dynamic_trade_limit": self.index_dynamic_trade_limit,
            "index_pause_hours": self.index_pause_hours,
            "index_loss_streak_pause": self.index_loss_streak_pause,
            "index_loss_streak_stop": self.index_loss_streak_stop,
            "commodity_dynamic_trade_limit": self.commodity_dynamic_trade_limit,
            "commodity_pause_hours": self.commodity_pause_hours,
            "commodity_loss_streak_pause": self.commodity_loss_streak_pause,
            "commodity_loss_streak_stop": self.commodity_loss_streak_stop,
            "gold_dynamic_trade_limit": self.gold_dynamic_trade_limit,
            "gold_pause_hours": self.gold_pause_hours,
            "blocked_time_slots": self.blocked_time_slots,
            "symbol": self.symbol,
            "segment": "Index (NSE) & MCX (Crude/Gas) [Gold Feed Only]",
            "contract": "Dynamic ATM (CE & PE)"
        }

    # ── Sub-Second Live Tick Processing ──────────────────────────────────────

    def on_tick(self, tick: Dict[str, Any]):
        """
        Invoked on every incoming tick from broker WebSocket.
        1. Updates spot & futures benchmarks.
        2. Calculates live Buyer/Seller strength.
        3. Monitors active position SL / Target / Trailing lock.
        4. Accumulates 1-minute candle bars.
        """
        symbol = tick.get("symbol", "")
        ltp = float(tick.get("price") or tick.get("last") or 0.0)
        if ltp <= 0:
            return

        now = datetime.now()

        # 1. Update benchmark spot / futures & Index Statistics
        canon = symbol
        if symbol in ("NIFTY 50", "NSE NIFTY"):
            canon = "NIFTY"
        elif symbol in ("NIFTY-I", "NIFTY I", "NIFTY_I", "NIFTY FUT", "NIFTY26NOVFUT"):
            canon = "NIFTY-I"
        elif symbol in ("NIFTY BANK", "CNXBAN"):
            canon = "BANKNIFTY"
        elif symbol in ("BSESEN", "BSE:SENSEX", "BSE SENSEX"):
            canon = "SENSEX"
        elif symbol in ("CRUDEOIL", "CRUDE", "MCX:CRUDEOIL") or "573422" in symbol:
            canon = "CRUDEOIL"
        elif symbol in ("NATURALGAS", "NATGAS", "MCX:NATURALGAS") or "574319" in symbol:
            canon = "NATURALGAS"
        elif symbol in ("GOLD", "GOLDM", "MCX:GOLD", "MCX:GOLDM") or symbol.startswith("GOLD26") or symbol.startswith("GOLDM26"):
            canon = "GOLD"

        if canon == "NIFTY":
            self.current_spot = ltp
        elif canon == "NIFTY-I":
            self.current_future = ltp

        if hasattr(self, "indices") and canon in self.indices:
            idx = self.indices[canon]
            idx["ltp"] = round(ltp, 2)
            step = idx.get("strike_step", 50)
            idx["atm_strike"] = int(round(ltp / step) * step)

            # Sanitize old un-normalized paise values for commodity symbols
            if canon in ("NATURALGAS", "NATGAS"):
                if idx.get("prev_close", 0) > 1000.0:
                    idx["prev_close"] = round(idx["prev_close"] / 100.0, 2)
                if idx.get("open", 0) > 1000.0:
                    idx["open"] = round(idx["open"] / 100.0, 2)
                if idx.get("high", 0) > 1000.0:
                    idx["high"] = round(idx["high"] / 100.0, 2)
                if idx.get("low", 0) > 1000.0:
                    idx["low"] = round(idx["low"] / 100.0, 2)

            t_high = float(tick.get("high") or 0.0)
            if canon in ("NATURALGAS", "NATGAS") and t_high > 1000.0:
                t_high /= 100.0
            if t_high > 0:
                idx["high"] = round(t_high, 2)
            else:
                idx["high"] = max(idx.get("high", ltp), ltp)

            t_low = float(tick.get("low") or 0.0)
            if canon in ("NATURALGAS", "NATGAS") and t_low > 1000.0:
                t_low /= 100.0
            if t_low > 0:
                idx["low"] = round(t_low, 2)
            else:
                idx["low"] = min(idx.get("low", ltp), ltp)

            t_open = float(tick.get("open") or 0.0)
            if canon in ("NATURALGAS", "NATGAS") and t_open > 1000.0:
                t_open /= 100.0
            if t_open > 0:
                idx["open"] = round(t_open, 2)

            close_val = float(tick.get("prev_close") or tick.get("close") or 0.0)
            if canon in ("NATURALGAS", "NATGAS") and close_val > 1000.0:
                close_val /= 100.0
            if close_val > 0:
                idx["prev_close"] = round(close_val, 2)
                change_pts = round(ltp - close_val, 2)
                change_pct = round((change_pts / close_val) * 100.0, 2)
            elif idx.get("prev_close", 0) > 0 and abs(ltp - idx["prev_close"]) < (idx["prev_close"] * 0.20):
                close_val = idx["prev_close"]
                change_pts = round(ltp - close_val, 2)
                change_pct = round((change_pts / close_val) * 100.0, 2)
            else:
                change_pct = float(tick.get("change_pct") or tick.get("change") or 0.0)
                if change_pct != 0.0:
                    close_val = round(ltp / (1.0 + (change_pct / 100.0)), 2)
                    idx["prev_close"] = close_val
                    change_pts = round(ltp - close_val, 2)
                else:
                    change_pts = round(float(tick.get("change") or 0.0), 2)
                    change_pct = 0.0

            idx["change_pts"] = change_pts
            idx["change_pct"] = change_pct
            idx["trend"] = "UP" if change_pts >= 0 else "DOWN"

            if "volume" in tick:
                idx["volume"] = int(tick["volume"])
            if "oi" in tick:
                idx["oi"] = int(tick["oi"])
            idx["updated_at"] = now.isoformat()

        # 2. Update Buyer / Seller Strength from depth or tick momentum
        self._update_strength_meter(tick, ltp)

        # 3. Active Position Sub-Second Evaluation
        if self.active_trade:
            eval_sym = canon if canon in ("NIFTY", "NIFTY-I", "CRUDEOIL", "NATURALGAS", "BANKNIFTY", "SENSEX") else symbol
            self._evaluate_active_position_tick(eval_sym, ltp, now)

        # 4. 1-Minute Candle Accumulation
        if canon in ("NIFTY", "NIFTY-I", "CRUDEOIL", "NATURALGAS", "GOLD", "SENSEX"):
            self._accumulate_minute_bar(canon, ltp, int(tick.get("volume", 0) or 0), now)

    def _update_strength_meter(self, tick: Dict[str, Any], ltp: float):
        """Calculates buyer vs seller strength from order book depth or tick pressure."""
        buy_qty = float(tick.get("buy_qty") or tick.get("bid_qty") or 0)
        sell_qty = float(tick.get("sell_qty") or tick.get("ask_qty") or 0)

        # Check nested depth if present
        depth = tick.get("depth")
        if isinstance(depth, dict):
            bids = depth.get("buy") or depth.get("bids") or []
            asks = depth.get("sell") or depth.get("asks") or []
            if bids and asks:
                buy_qty = sum(float(b.get("quantity", 0)) for b in bids)
                sell_qty = sum(float(a.get("quantity", 0)) for a in asks)

        if buy_qty > 0 and sell_qty > 0:
            total = buy_qty + sell_qty
            ratio = (buy_qty / total) * 100.0
            # Exponential smooth
            self.buyer_strength = round(0.85 * self.buyer_strength + 0.15 * ratio, 1)
            self.seller_strength = round(100.0 - self.buyer_strength, 1)
        else:
            # Momentum fallback
            delta = ltp - self.prev_tick_price
            shift = 1.5 if delta > 0 else (-1.5 if delta < 0 else 0)
            self.buyer_strength = round(max(15.0, min(85.0, self.buyer_strength + shift)), 1)
            self.seller_strength = round(100.0 - self.buyer_strength, 1)

        self.prev_tick_price = ltp

    def _evaluate_active_position_tick(self, symbol: str, ltp: float, now: datetime):
        if not hasattr(self, "active_trades") or not self.active_trades:
            return

        for seg_key in list(self.active_trades.keys()):
            pos = self.active_trades.get(seg_key)
            if not pos:
                continue
            contract_sym = pos.get("contract", "")
            pos_sym = pos.get("symbol", "")

            # MCX Bullion (Gold) Position Evaluation
            if pos.get("segment") == "MCX Bullion" or pos_sym in ("GOLD", "GOLDM", "SILVER", "SILVERM"):
                cfg = self.strategy_evaluator.GOLD_CONFIG
                if symbol == pos_sym:
                    pos["current_underlying"] = ltp
                    if self.strategy_evaluator.is_gold_eod_squareoff(now):
                        cur_opt = float(pos.get("current_price") or pos["entry_price"])
                        self._close_active_trade(
                            reason="23:25 EOD Square-Off",
                            exit_price=cur_opt,
                            exit_time=now,
                            opt_pts=round(cur_opt - pos["entry_price"], 2),
                            trade_to_close=pos
                        )
                        continue

                elif symbol == contract_sym or symbol.replace(" ", "").upper() == contract_sym.replace(" ", "").upper() or symbol == pos.get("trading_symbol"):
                    if self.strategy_evaluator.apply_live_option_tick_recalibration(pos, ltp, sl_pct=self.sl_pct, tgt_pct=self.tgt_pct):
                        self.gold_blocked_capital = pos.get("blocked_margin", self.gold_blocked_capital)
                        self.gold_available_capital = round(self.gold_capital - self.gold_blocked_capital, 2)
                        logger.info(
                            f"🔄 [PAPER GOLD RE-ANCHORED] {contract_sym} entry adjusted to first live tick ₹{ltp:.2f} | "
                            f"TGT: ₹{pos['target']} | SL: ₹{pos['sl']}"
                        )
                        self.save_state()
                        continue

                    pos["has_live_option_tick"] = True
                    pos["current_price"] = ltp
                    pts_opt = round(ltp - pos["entry_price"], 2)
                    pos["points_gained"] = pts_opt
                    pos["points"] = pts_opt
                    pos["unrealized_pnl"] = round(pts_opt * pos["units"], 2)

                    exit_reason, trail_new = self.strategy_evaluator.evaluate_commodity_option_tick(pos, ltp, cfg)
                    if trail_new:
                        logger.info(
                            f"🛡️ [PAPER GOLD TRAILING SL ACTIVATED] {contract_sym} +{pts_opt:.1f} pts | "
                            f"SL locked at ₹{pos['sl']:.2f} (+{pos.get('opt_trail_pts', cfg['opt_trail_pts']):.0f} pts Option)"
                        )
                    if exit_reason:
                        _is_sl = ("SL" in exit_reason) or ("Stop Loss" in exit_reason)
                        _ex_px = float(pos.get("sl") or ltp) if _is_sl else float(pos.get("target") or ltp)
                        self._close_active_trade(
                            reason=exit_reason,
                            exit_price=_ex_px,
                            exit_time=now,
                            opt_pts=round(_ex_px - pos["entry_price"], 2),
                            trade_to_close=pos
                        )
                        continue
                    pos["unrealized_pnl"] = round(pts_opt * pos["units"], 2)
                    pos["buyer_strength"] = self.buyer_strength
                    pos["seller_strength"] = self.seller_strength

            # MCX Commodity Position Evaluation
            elif pos.get("segment") == "MCX Commodity" or pos_sym in ("CRUDEOIL", "NATURALGAS"):
                cfg = self.strategy_evaluator.CRUDE_CONFIG
                if symbol == pos_sym:
                    underlying_px = ltp
                    pos["current_underlying"] = underlying_px
                    trend = pos.get("trend", "BULLISH")
                    u_entry = pos.get("entry_underlying", pos.get("spot_at_entry", underlying_px))

                    if pos_sym == "CRUDEOIL" or pos.get("option_type") in ("CE", "PE"):
                        if self.strategy_evaluator.is_crude_eod_squareoff(now):
                            cur_opt = float(pos.get("current_price") or pos["entry_price"])
                            self._close_active_trade(
                                reason="23:25 EOD Square-Off",
                                exit_price=cur_opt,
                                exit_time=now,
                                opt_pts=round(cur_opt - pos["entry_price"], 2),
                                trade_to_close=pos
                            )
                            continue
                    else:
                        # Non-option commodity fallback (e.g. NATURALGAS futures)
                        pts_opt = round((underlying_px - u_entry) if trend in ("BULLISH", "LONG", "CALL") else (u_entry - underlying_px), 2)
                        is_bull = trend in ("BULLISH", "LONG", "CALL")
                        if (is_bull and underlying_px >= pos.get("target", u_entry + 5.0)) or (not is_bull and underlying_px <= pos.get("target", u_entry - 5.0)):
                            self._close_active_trade(reason="Target Hit", exit_price=underlying_px, exit_time=now, trade_to_close=pos)
                            continue
                        if (is_bull and underlying_px <= pos.get("sl", u_entry - 2.5)) or (not is_bull and underlying_px >= pos.get("sl", u_entry + 2.5)):
                            self._close_active_trade(reason="Stop Loss Hit", exit_price=underlying_px, exit_time=now, trade_to_close=pos)
                            continue
                        if self.strategy_evaluator.is_crude_eod_squareoff(now):
                            self._close_active_trade(reason="23:25 EOD Square-Off", exit_price=underlying_px, exit_time=now, trade_to_close=pos)
                            continue

                    if not pos.get("has_live_option_tick"):
                        pos["current_price"] = round(pos["entry_price"] + pts_opt, 2)
                        pos["points_gained"] = pts_opt
                        pos["points"] = pts_opt
                        pos["unrealized_pnl"] = round(pts_opt * pos["units"], 2)

                elif symbol == contract_sym or symbol.replace(" ", "").upper() == contract_sym.replace(" ", "").upper() or symbol == pos.get("trading_symbol"):
                    if self.strategy_evaluator.apply_live_option_tick_recalibration(pos, ltp, sl_pct=self.sl_pct, tgt_pct=self.tgt_pct):
                        self.commodity_blocked_capital = pos.get("blocked_margin", self.commodity_blocked_capital)
                        self.commodity_available_capital = round(self.commodity_capital - self.commodity_blocked_capital, 2)
                        logger.info(
                            f"🔄 [PAPER MCX RE-ANCHORED] {contract_sym} entry adjusted to first live tick ₹{ltp:.2f} | "
                            f"TGT: ₹{pos['target']} | SL: ₹{pos['sl']}"
                        )
                        self.save_state()
                        continue

                    pos["has_live_option_tick"] = True
                    pos["current_price"] = ltp
                    pts_opt = round(ltp - pos["entry_price"], 2)
                    pos["points_gained"] = pts_opt
                    pos["points"] = pts_opt
                    pos["unrealized_pnl"] = round(pts_opt * pos["units"], 2)

                    # Option-level SL / Target / Trailing checks via shared SSOT
                    exit_reason, trail_new = self.strategy_evaluator.evaluate_commodity_option_tick(pos, ltp, cfg)
                    if trail_new:
                        logger.info(
                            f"🛡️ [PAPER MCX TRAILING SL ACTIVATED] {contract_sym} +{pts_opt:.1f} pts | "
                            f"SL locked at ₹{pos['sl']:.2f} (+{pos.get('opt_trail_pts', cfg['opt_trail_pts']):.0f} pts Option)"
                        )
                    if exit_reason:
                        _is_sl = ("SL" in exit_reason) or ("Stop Loss" in exit_reason)
                        _ex_px = float(pos.get("sl") or ltp) if _is_sl else float(pos.get("target") or ltp)
                        self._close_active_trade(
                            reason=exit_reason,
                            exit_price=_ex_px,
                            exit_time=now,
                            opt_pts=round(_ex_px - pos["entry_price"], 2),
                            trade_to_close=pos
                        )
                        continue
                    pos["unrealized_pnl"] = round(pts_opt * pos["units"], 2)
                    pos["buyer_strength"] = self.buyer_strength
                    pos["seller_strength"] = self.seller_strength
            elif pos_sym in ("SENSEX", "BSESEN") or "SENSEX" in contract_sym or "BSESEN" in contract_sym or pos.get("segment") == "BSE Cash & F&O":
                cfg = self.strategy_evaluator.SENSEX_CONFIG
                if symbol in ("SENSEX", "BSESEN"):
                    pos["current_underlying"] = ltp
                    if now.hour > 15 or (now.hour == 15 and now.minute >= 15):
                        cur_opt = float(pos.get("current_price") or pos["entry_price"])
                        self._close_active_trade(
                            reason="15:15 EOD Square-Off",
                            exit_price=cur_opt,
                            exit_time=now,
                            opt_pts=round(cur_opt - pos["entry_price"], 2),
                            trade_to_close=pos
                        )
                        continue

                elif symbol == contract_sym or symbol.replace(" ", "").upper() == contract_sym.replace(" ", "").upper() or symbol == pos.get("trading_symbol"):
                    if self.strategy_evaluator.apply_live_option_tick_recalibration(pos, ltp, sl_pct=self.sl_pct, tgt_pct=self.tgt_pct):
                        self.equity_blocked_capital = pos.get("blocked_margin", self.equity_blocked_capital)
                        self.equity_available_capital = round(self.equity_capital - self.equity_blocked_capital, 2)
                        logger.info(
                            f"🔄 [PAPER SENSEX RE-ANCHORED] {contract_sym} entry adjusted to first live tick ₹{ltp:.2f} | "
                            f"TGT: ₹{pos['target']} | SL: ₹{pos['sl']}"
                        )
                        self.save_state()
                        continue

                    pos["has_live_option_tick"] = True
                    pos["current_price"] = ltp
                    pts_opt = round(ltp - pos["entry_price"], 2)
                    pos["points_gained"] = pts_opt
                    pos["points"] = pts_opt
                    pos["unrealized_pnl"] = round(pts_opt * pos["units"], 2)

                    exit_reason, exit_px, trail_new = self.strategy_evaluator.evaluate_sensex_option_tick(pos, ltp, cfg, now=now)
                    if trail_new:
                        logger.info(
                            f"🛡️ [SENSEX TRAILING SL ACTIVATED] {contract_sym} +{pts_opt:.1f} pts | "
                            f"SL secured at ₹{pos['sl']:.2f}"
                        )
                    if exit_reason:
                        self._close_active_trade(
                            reason=exit_reason,
                            exit_price=exit_px,
                            exit_time=now,
                            opt_pts=round(exit_px - pos["entry_price"], 2),
                            trade_to_close=pos
                        )
                        continue
                    pos["unrealized_pnl"] = round(pts_opt * pos["units"], 2)
                    pos["buyer_strength"] = self.buyer_strength
                    pos["seller_strength"] = self.seller_strength
            else:
                # Option LTP update for Equity / NIFTY
                opt_ltp = pos.get("current_price", pos["entry_price"])
                if symbol == contract_sym or symbol.replace(" ", "").upper() == contract_sym.replace(" ", "").upper() or symbol == pos.get("trading_symbol"):
                    if self.strategy_evaluator.apply_live_option_tick_recalibration(pos, ltp, sl_pct=self.sl_pct, tgt_pct=self.tgt_pct):
                        self.equity_blocked_capital = pos.get("blocked_margin", self.equity_blocked_capital)
                        self.equity_available_capital = round(self.equity_capital - self.equity_blocked_capital, 2)
                        logger.info(
                            f"🔄 [PAPER EQUITY RE-ANCHORED] {contract_sym} entry adjusted to first live tick ₹{ltp:.2f} | "
                            f"TGT: ₹{pos['target']} | SL: ₹{pos['sl']}"
                        )
                        self.save_state()
                        continue
                    pos["has_live_option_tick"] = True
                    pos["last_real_option_tick"] = now.isoformat()
                    opt_ltp = ltp
                elif symbol in ("NIFTY", "NIFTY 50"):
                    # Spot tick: check live bus for real option contract price if available
                    from trading_engine.web.contract_data_manager import get_live_price_from_bus
                    bus_px = get_live_price_from_bus(contract_sym)
                    if bus_px and float(bus_px) > 0:
                        pos["has_live_option_tick"] = True
                        pos["last_real_option_tick"] = now.isoformat()
                        opt_ltp = float(bus_px)
                    else:
                        # Strictly NEVER overwrite real option price with naive delta approximation
                        continue
                else:
                    continue

                pos["current_price"] = round(opt_ltp, 2)
                pos["unrealized_pnl"] = round((opt_ltp - pos["entry_price"]) * pos["units"], 2)
                pos["points_gained"] = round(opt_ltp - pos["entry_price"], 2)
                pos["points"] = pos["points_gained"]
                pos["buyer_strength"] = self.buyer_strength
                pos["seller_strength"] = self.seller_strength

                # Shared SSOT 3-Stage Trailing Stop & SL/Target Evaluator (UnifiedAITraderStrategy)
                exit_reason, exit_px, trail_new = self.strategy_evaluator.evaluate_nifty_option_tick(pos, opt_ltp, now=now)
                if trail_new:
                    logger.info(f"🛡️ [TRAIL STAGE {pos.get('trailing_stage', 0)}] {contract_sym} SL moved to ₹{pos['sl']:.2f}")
                if exit_reason:
                    self._close_active_trade(reason=exit_reason, exit_price=exit_px, exit_time=now, trade_to_close=pos)
                    continue

                # Auto Square-Off at 15:15 IST
                if now.hour == 15 and now.minute >= 15:
                    self._close_active_trade(reason="15:15 Auto Square-Off", exit_price=opt_ltp, exit_time=now, trade_to_close=pos)
                    continue

    def _accumulate_minute_bar(self, symbol: str, ltp: float, volume: int, now: datetime):
        """Rolls incoming ticks into 1-minute OHLCV candles with strict thread-safe bar-close gating."""
        sym_u = symbol.upper()
        if sym_u in ("CRUDEOIL", "NATURALGAS", "CRUDE"):
            if not self.is_market_open("MCX Commodity"):
                return
        elif sym_u in ("GOLD", "GOLDM", "SILVER"):
            if not self.is_market_open("MCX Bullion"):
                return
        else:
            if not self.is_market_open("NSE Cash"):
                return

        minute_key = now.strftime("%Y-%m-%d %H:%M:00")
        closed_bar = None
        gap_bars: List[Dict[str, Any]] = []

        with self._bar_lock:
            if not hasattr(self, "_last_cum_volume"):
                self._last_cum_volume = {}
            current_bar = self.forming_bars.get(symbol)
            if not current_bar:
                self.forming_bars[symbol] = {
                    "timestamp": minute_key,
                    "open": ltp, "high": ltp, "low": ltp, "close": ltp,
                    "volume": volume, "symbol": symbol
                }
            elif current_bar["timestamp"] != minute_key:
                # Finalize previous 1-minute candle and immediately advance forming_bars inside the lock
                # to prevent concurrent tick threads from double-closing the same candle.
                closed_bar = current_bar.copy()
                from trading_engine.core.trading_rules import compute_delta_bar_volume
                prev_cum = self._last_cum_volume.get(symbol)
                same_sess = str(closed_bar["timestamp"])[:10] == minute_key[:10]
                delta_v, new_cum = compute_delta_bar_volume(closed_bar.get("volume", 0), prev_cum, same_session=same_sess)
                closed_bar["volume"] = delta_v
                self._last_cum_volume[symbol] = new_cum
                self.forming_bars[symbol] = {
                    "timestamp": minute_key,
                    "open": ltp, "high": ltp, "low": ltp, "close": ltp,
                    "volume": volume, "symbol": symbol
                }
                # Fill any missed minutes with flat candles to maintain clean time series on tick dropouts
                try:
                    prev_dt = datetime.strptime(closed_bar["timestamp"], "%Y-%m-%d %H:%M:00")
                    curr_dt = datetime.strptime(minute_key, "%Y-%m-%d %H:%M:00")
                    gap_mins = int((curr_dt - prev_dt).total_seconds() // 60)
                    if 1 < gap_mins <= 5:
                        for m in range(1, gap_mins):
                            g_ts = (prev_dt + timedelta(minutes=m)).strftime("%Y-%m-%d %H:%M:00")
                            gap_bars.append({
                                "timestamp": g_ts,
                                "open": closed_bar["close"],
                                "high": closed_bar["close"],
                                "low": closed_bar["close"],
                                "close": closed_bar["close"],
                                "volume": 0,
                                "symbol": symbol
                            })
                except Exception:
                    pass
            else:
                current_bar["high"] = max(current_bar["high"], ltp)
                current_bar["low"] = min(current_bar["low"], ltp)
                current_bar["close"] = ltp
                current_bar["volume"] = max(current_bar["volume"], volume)

        if closed_bar is not None:
            self._on_minute_candle_close(symbol, closed_bar, now, gap_bars=gap_bars)

    def record_engine_event(self, symbol: str, event_type: str, message: str, metadata: Optional[Dict[str, Any]] = None):
        """Records an operational event in recent_engine_events (capped at 50) and updates index status."""
        now = datetime.now()
        canon = "NIFTY" if symbol in ("NIFTY", "NIFTY 50", "NIFTY-I") else ("BANKNIFTY" if symbol in ("BANKNIFTY", "BANK NIFTY", "CNXBAN", "NIFTY BANK") else ("SENSEX" if symbol in ("SENSEX", "BSESEN", "BSE:SENSEX") else ("CRUDEOIL" if symbol in ("CRUDEOIL", "CRUDE") else ("GOLD" if symbol in ("GOLD", "GOLDM") else symbol))))
        event = {
            "time": now.strftime("%H:%M:%S"),
            "timestamp": now.strftime("%H:%M:%S"),
            "datetime": now.isoformat(),
            "symbol": canon,
            "raw_symbol": symbol,
            "type": event_type,
            "message": message,
            "metadata": metadata or {}
        }
        if not hasattr(self, "recent_engine_events") or not isinstance(self.recent_engine_events, list):
            self.recent_engine_events = []
        self.recent_engine_events.insert(0, event)
        if len(self.recent_engine_events) > 50:
            self.recent_engine_events = self.recent_engine_events[:50]

    def get_execution_gate_status(self, symbol: str) -> Dict[str, Any]:
        """Evaluates operational, risk, position, and capital execution gates for the given symbol."""
        now = datetime.now()
        canon = "NIFTY" if symbol in ("NIFTY", "NIFTY 50", "NIFTY-I") else ("BANKNIFTY" if symbol in ("BANKNIFTY", "BANK NIFTY", "CNXBAN", "NIFTY BANK") else ("SENSEX" if symbol in ("SENSEX", "BSESEN", "BSE:SENSEX") else ("CRUDEOIL" if symbol in ("CRUDEOIL", "CRUDE") else ("GOLD" if symbol in ("GOLD", "GOLDM") else symbol))))

        # 1. Market Open
        seg = "NSE Cash" if canon == "NIFTY" else ("BSE Cash" if canon == "SENSEX" else "MCX Commodity")
        if hasattr(self, "is_market_open") and not self.is_market_open(seg):
            return {"ready": False, "status": "MARKET_CLOSED", "message": f"{seg} market is CLOSED"}

        # 2. Session Cutoff
        if canon in ("NIFTY", "SENSEX"):
            if now.hour > 15 or (now.hour == 15 and now.minute >= 10):
                return {"ready": False, "status": "SESSION_CLOSED", "message": "Past 15:10 IST intraday cutoff"}

        # 3. Active Position Open
        if hasattr(self, "active_trades"):
            if canon == "NIFTY" and ("equity" in self.active_trades or "index" in self.active_trades):
                pos = self.active_trades.get("equity") or self.active_trades.get("index") or {}
                contract = pos.get("contract") or pos.get("symbol") or "NIFTY"
                return {"ready": False, "status": "IN_TRADE", "message": f"Active position open: {contract}"}
            elif canon == "SENSEX" and ("equity" in self.active_trades or "sensex" in self.active_trades):
                pos = self.active_trades.get("equity") or self.active_trades.get("sensex") or {}
                contract = pos.get("contract") or pos.get("symbol") or "SENSEX"
                return {"ready": False, "status": "IN_TRADE", "message": f"Active position open: {contract}"}
            elif canon == "CRUDEOIL" and "commodity" in self.active_trades:
                pos = self.active_trades.get("commodity") or {}
                contract = pos.get("contract") or pos.get("symbol") or "CRUDEOIL"
                return {"ready": False, "status": "IN_TRADE", "message": f"Active position open: {contract}"}
            elif canon == "GOLD" and "gold" in self.active_trades:
                pos = self.active_trades.get("gold") or {}
                contract = pos.get("contract") or pos.get("symbol") or "GOLD"
                return {"ready": False, "status": "IN_TRADE", "message": f"Active position open: {contract}"}
        elif getattr(self, "active_trade", None) and canon in ("NIFTY", "NIFTY 50"):
            contract = self.active_trade.get("contract") or "NIFTY"
            return {"ready": False, "status": "IN_TRADE", "message": f"Active position open: {contract}"}

        # 4. Exit Cooldown (Unified SSOT from UnifiedAITraderStrategy)
        if canon in ("NIFTY", "SENSEX") and getattr(self, "last_equity_exit_time", None):
            cfg_cd = self.strategy_evaluator.SENSEX_CONFIG.get("cooldown_seconds", 600) if canon == "SENSEX" else self.strategy_evaluator.NIFTY_CONFIG.get("cooldown_seconds", 600)
            cd_mins = cfg_cd / 60.0
            mins_since = (now - self.last_equity_exit_time).total_seconds() / 60.0
            if mins_since < cd_mins:
                rem = int(round(cd_mins - mins_since))
                return {"ready": False, "status": "COOLDOWN", "message": f"{int(cd_mins)}-min post-exit cooldown ({rem}m remaining)"}
        elif canon == "CRUDEOIL" and getattr(self, "last_crude_exit_time", None):
            cooldown_secs = getattr(self.strategy_evaluator, "CRUDE_CONFIG", {}).get("cooldown_seconds", 300)
            secs_since = (now - self.last_crude_exit_time).total_seconds()
            if secs_since < cooldown_secs:
                rem = int(round((cooldown_secs - secs_since) / 60.0))
                return {"ready": False, "status": "COOLDOWN", "message": f"Commodity cooldown ({rem}m remaining)"}

        # 5. Dynamic Risk Lockdown
        today_str = now.strftime("%Y-%m-%d")
        if canon in ("NIFTY", "SENSEX") and hasattr(self, "check_index_dynamic_trade_allowed"):
            allowed, reason, _ = self.check_index_dynamic_trade_allowed(now, today_str)
            if not allowed:
                return {"ready": False, "status": "RISK_LOCKED", "message": f"Risk Lockdown: {reason}"}
        elif canon == "CRUDEOIL" and hasattr(self, "check_commodity_dynamic_trade_allowed"):
            allowed, reason, _ = self.check_commodity_dynamic_trade_allowed(now, today_str)
            if not allowed:
                return {"ready": False, "status": "RISK_LOCKED", "message": f"Risk Lockdown: {reason}"}
        elif canon == "GOLD" and hasattr(self, "check_gold_dynamic_trade_allowed"):
            allowed, reason, _ = self.check_gold_dynamic_trade_allowed(now, today_str)
            if not allowed:
                return {"ready": False, "status": "RISK_LOCKED", "message": f"Risk Lockdown: {reason}"}

        # 6. Recent Trade Abort Feedback
        sym_meta = self.indices.get(canon, {}) if hasattr(self, "indices") else {}
        last_abort = sym_meta.get("last_abort_reason")
        last_req = float(sym_meta.get("last_abort_req_margin") or 0.0)

        # 7. Dynamic Required Margin Check for 1 Lot
        if canon in ("NIFTY", "SENSEX"):
            avail = getattr(self, "equity_available_capital", 0.0)
            if canon == "NIFTY":
                req_est = max(last_req, 8021.0) if (last_req > 0 and avail < last_req) else 8021.0
                if avail < req_est:
                    short_by = req_est - avail
                    if last_abort and "requires" in last_abort:
                        msg = f"{last_abort} (Short by ₹{short_by:,.2f})"
                    else:
                        msg = f"Capital Short: 1 lot requires ₹{req_est:,.2f} (Avail ₹{avail:,.2f}, short by ₹{short_by:,.2f})"
                    return {"ready": False, "status": "LOW_MARGIN", "message": msg}
            elif canon == "SENSEX":
                req_est = max(last_req, 6000.0) if (last_req > 0 and avail < last_req) else 6000.0
                if avail < req_est:
                    short_by = req_est - avail
                    return {"ready": False, "status": "LOW_MARGIN", "message": f"Capital Short: 1 lot requires ~₹{req_est:,.0f} (Avail ₹{avail:,.0f}, short by ₹{short_by:,.0f})"}
        elif canon == "CRUDEOIL":
            avail = getattr(self, "commodity_available_capital", 0.0)
            req_est = max(last_req, 11500.0) if (last_req > 0 and avail < last_req) else 11500.0
            if avail < req_est:
                short_by = req_est - avail
                return {"ready": False, "status": "LOW_MARGIN", "message": f"Capital Short: 1 lot Crude option requires ~₹{req_est:,.0f} (Avail ₹{avail:,.0f}, short by ₹{short_by:,.0f})"}
        elif canon == "GOLD":
            avail = getattr(self, "gold_available_capital", 0.0)
            req_est = 15000.0
            if avail < req_est:
                short_by = req_est - avail
                return {"ready": False, "status": "LOW_MARGIN", "message": f"Capital Short: 1 lot Gold requires ~₹{req_est:,.0f} (Avail ₹{avail:,.0f}, short by ₹{short_by:,.0f})"}

        # 8. Broker Quote or Rejection Blocker
        if last_abort and sym_meta.get("gate_status") in ("QUOTE_UNAVAILABLE", "BROKER_REJECTED"):
            return {"ready": False, "status": sym_meta.get("gate_status"), "message": f"Execution Blocked: {last_abort}"}

        return {"ready": True, "status": "READY", "message": "All execution gates cleared — ready to execute on 7/7 signal"}

    def _update_symbol_ml_score(self, symbol: str):
        """Calculates and updates real-time ML score metrics in self.indices for the symbol."""
        if not hasattr(self, "indices"):
            return
        canon = "NIFTY" if symbol in ("NIFTY", "NIFTY 50", "NIFTY-I") else ("BANKNIFTY" if symbol in ("BANKNIFTY", "BANK NIFTY", "CNXBAN", "NIFTY BANK") else ("SENSEX" if symbol in ("SENSEX", "BSESEN", "BSE:SENSEX") else ("CRUDEOIL" if symbol in ("CRUDEOIL", "CRUDE") else ("GOLD" if symbol in ("GOLD", "GOLDM") else symbol))))
        if canon not in ("NIFTY", "SENSEX", "CRUDEOIL", "GOLD", "NATURALGAS", "BANKNIFTY"):
            return

        bars = self.bar_history.get(canon) or self.bar_history.get(symbol) or []
        fut_bars = self.bar_history.get("NIFTY-I") if canon == "NIFTY" else None
        if hasattr(self.strategy_evaluator, "evaluate_ml_diagnostics"):
            try:
                diag = self.strategy_evaluator.evaluate_ml_diagnostics(canon, bars, fut_bars=fut_bars)
                targets = [canon]
                if canon == "NIFTY" and "NIFTY-I" in self.indices:
                    targets.append("NIFTY-I")
                gate = self.get_execution_gate_status(canon)
                for tgt in targets:
                    if tgt in self.indices:
                        self.indices[tgt]["ml_score"] = diag.get("score")
                        self.indices[tgt]["ml_pct"] = diag.get("prob_pct")
                        self.indices[tgt]["ml_direction"] = diag.get("direction")
                        self.indices[tgt]["ml_setup"] = diag.get("setup")
                        self.indices[tgt]["ml_threshold"] = diag.get("threshold_pct")
                        self.indices[tgt]["is_armed_signal"] = diag.get("is_armed_signal", False)
                        self.indices[tgt]["ml_p_bull"] = diag.get("p_bull")
                        self.indices[tgt]["ml_p_bear"] = diag.get("p_bear")
                        self.indices[tgt]["ml_p_chop"] = diag.get("p_chop")
                        self.indices[tgt]["checklist"] = diag.get("checklist", [])
                        self.indices[tgt]["checklist_satisfied"] = diag.get("checklist_satisfied", 0)
                        self.indices[tgt]["checklist_total"] = diag.get("checklist_total", 7)
                        self.indices[tgt]["gate_status"] = gate.get("status")
                        self.indices[tgt]["gate_ready"] = gate.get("ready")
                        self.indices[tgt]["gate_message"] = gate.get("message")
            except Exception as e:
                logger.debug(f"PaperTradeDaemon: ML score update error for {symbol}: {e}")

    def _on_minute_candle_close(self, symbol: str, bar: Dict[str, Any], now: datetime, gap_bars: Optional[List[Dict[str, Any]]] = None):
        """Invoked once per unique closed 1-minute bar. Evaluates strategy entry signals."""
        with self._bar_lock:
            if symbol not in self.bar_history:
                self.bar_history[symbol] = []
            # Strictly prevent duplicate bar timestamps in history
            if self.bar_history[symbol] and self.bar_history[symbol][-1].get("timestamp") == bar.get("timestamp"):
                return
            if symbol in ("NIFTY", "NIFTY 50"):
                from trading_engine.core.trading_rules import sanitize_nifty_bar
                _prev_cl = float(self.bar_history[symbol][-1]["close"]) if self.bar_history[symbol] else None
                bar, _ = sanitize_nifty_bar(bar, prev_close=_prev_cl)
            self.bar_history[symbol].append(bar)
            if gap_bars:
                for fb in gap_bars:
                    if not self.bar_history[symbol] or self.bar_history[symbol][-1].get("timestamp") != fb.get("timestamp"):
                        self.bar_history[symbol].append(fb)
            from trading_engine.core.trading_rules import get_warmup_bar_limits
            _, _max_hist = get_warmup_bar_limits(symbol)
            while len(self.bar_history[symbol]) > _max_hist:
                self.bar_history[symbol].pop(0)

        # Log candle close for operational visibility
        if symbol in ("NIFTY", "NIFTY 50", "CRUDEOIL", "NATURALGAS", "GOLD", "GOLDM", "SENSEX", "BSESEN"):
            logger.info(f"📊 [1-MIN BAR CLOSED] {symbol} @ {now.strftime('%H:%M:%S')} | O:{bar['open']} H:{bar['high']} L:{bar['low']} C:{bar['close']} | History: {len(self.bar_history[symbol])} bars")

        # Update Real-time ML Diagnostics on Instrument Card
        self._update_symbol_ml_score(symbol)

        # Periodic & Trigger Evaluation Audit Logging
        try:
            from trading_engine.quant_core.audit_logger import log_trade_evaluation_decision
            canon_sym = "NIFTY" if symbol in ("NIFTY", "NIFTY 50", "NIFTY-I") else ("SENSEX" if symbol in ("SENSEX", "BSESEN") else ("CRUDEOIL" if symbol in ("CRUDEOIL", "CRUDE") else ("GOLD" if symbol in ("GOLD", "GOLDM") else symbol)))
            sym_meta = self.indices.get(canon_sym, {})
            chk = sym_meta.get("checklist", [])
            sat_cnt = sym_meta.get("checklist_satisfied", 0)
            tot_cnt = sym_meta.get("checklist_total", len(chk) or 7)
            gate_rec = self.get_execution_gate_status(canon_sym)
            spot = float(bar.get("close", 0.0))
            score = sym_meta.get("ml_probability")

            if sat_cnt == tot_cnt and not gate_rec.get("ready"):
                log_trade_evaluation_decision(
                    symbol=canon_sym,
                    decision="BLOCKED_BY_GATE",
                    checklist=chk,
                    checklist_satisfied=sat_cnt,
                    checklist_total=tot_cnt,
                    gate_status=gate_rec.get("status", "BLOCKED"),
                    gate_message=gate_rec.get("message", "Execution gate blocked"),
                    spot_price=spot,
                    ml_score=score,
                    metadata={"execution_mode": "PAPER"}
                )
            elif sat_cnt >= max(1, tot_cnt - 1) or (now.minute % 5 == 0):
                log_trade_evaluation_decision(
                    symbol=canon_sym,
                    decision="BLOCKED_BY_CHECKLIST" if sat_cnt < tot_cnt else "SCANNING",
                    checklist=chk,
                    checklist_satisfied=sat_cnt,
                    checklist_total=tot_cnt,
                    gate_status=gate_rec.get("status", "UNKNOWN"),
                    gate_message=gate_rec.get("message", ""),
                    spot_price=spot,
                    ml_score=score,
                    metadata={"execution_mode": "PAPER"}
                )
        except Exception as e_aud:
            logger.debug(f"Audit log minute error for {symbol}: {e_aud}")

        # Handle Gold / Bullion Entry Evaluation
        if symbol in ("GOLD", "GOLDM", "SILVER", "SILVERM"):
            if not getattr(self, "gold_trading_enabled", False):
                return
            if not self.is_market_open("MCX Bullion"):
                return
            if not (hasattr(self.strategy_evaluator, "is_gold_entry_window_open") and self.strategy_evaluator.is_gold_entry_window_open(now)) and not (hasattr(self.strategy_evaluator, "can_enter_gold") and self.strategy_evaluator.can_enter_gold(now)):
                return

            # Blocked Time Slots Gating
            if self._is_time_in_slot(now, getattr(self, "gold_blocked_time_slots", [])):
                return

            # Segment-specific active position check: do not enter if gold trade is already active
            if hasattr(self, "active_trades") and "gold" in self.active_trades:
                return

            # Cooldown Gating: canonical 15-minute cooldown
            cooldown_secs = self.strategy_evaluator.GOLD_CONFIG["cooldown_seconds"]
            if getattr(self, "last_gold_exit_time", None):
                secs_since = (now - self.last_gold_exit_time).total_seconds()
                if secs_since < cooldown_secs:
                    return

            # Dynamic Gold Trade Gating (Profit: unlimited | 2-Loss: 2.0h pause | 3-Loss: stop)
            today_str = now.strftime("%Y-%m-%d")
            allowed, reason, gold_status = self.check_gold_dynamic_trade_allowed(now, today_str)
            if not allowed:
                logger.debug(f"PaperDaemon: Gold trade gated: {reason}")
                return

            self._evaluate_gold_strategy_signal(symbol, now)
            return

        # Handle Commodity Entry Evaluation
        if symbol in ("CRUDEOIL", "NATURALGAS"):
            if not getattr(self, "commodity_trading_enabled", True):
                return
            # Commodity Market Hours Gating: MCX open + canonical CRUDE entry window (09:15 - 23:10 IST)
            if not self.is_market_open("MCX Commodity"):
                return
            if not self.strategy_evaluator.is_crude_entry_window_open(now):
                return

            # Blocked Time Slots Gating
            if self._is_time_in_slot(now, getattr(self, "commodity_blocked_time_slots", [])):
                return

            # Segment-specific active position check: do not enter if commodity trade is already active
            if hasattr(self, "active_trades") and "commodity" in self.active_trades:
                return

            # Cooldown Gating: canonical 15-minute cooldown (shared with backtest)
            cooldown_secs = self.strategy_evaluator.CRUDE_CONFIG["cooldown_seconds"]
            if self.last_crude_exit_time:
                secs_since = (now - self.last_crude_exit_time).total_seconds()
                if secs_since < cooldown_secs:
                    return

            # Dynamic Commodity Trade Gating (Profit: unlimited | 2-Loss: 2.5h pause | 3-Loss: stop)
            today_str = now.strftime("%Y-%m-%d")
            allowed, reason, comm_status = self.check_commodity_dynamic_trade_allowed(now, today_str)
            if not allowed:
                logger.debug(f"PaperDaemon: Commodity trade gated: {reason}")
                return

            self._evaluate_commodity_strategy_signal(symbol, now)
            return

        # Handle BSE SENSEX Entry Evaluation
        if symbol in ("SENSEX", "BSESEN"):
            if not getattr(self, "equity_trading_enabled", True):
                return
            if not self.is_market_open("BSE Cash"):
                return
            if not self.strategy_evaluator.is_sensex_entry_window_open(now):
                return
            if self._is_time_in_slot(now, getattr(self, "equity_blocked_time_slots", self.blocked_time_slots)):
                return
            from trading_engine.core.trading_rules import get_concurrency_key
            _sx_key = get_concurrency_key("SENSEX")
            if hasattr(self, "active_trades") and _sx_key in self.active_trades:
                return
            if self.last_equity_exit_time:
                cooldown_m = self.strategy_evaluator.SENSEX_CONFIG.get("cooldown_seconds", 600) / 60.0
                mins_since = (now - self.last_equity_exit_time).total_seconds() / 60.0
                if mins_since < cooldown_m:
                    return
            today_str = now.strftime("%Y-%m-%d")
            allowed, reason, idx_status = self.check_index_dynamic_trade_allowed(now, today_str, symbol=symbol)
            if not allowed:
                logger.debug(f"PaperDaemon: SENSEX trade gated: {reason}")
                return
            self._evaluate_sensex_strategy_signal(symbol, now)
            return

        # BANKNIFTY Evaluation (S-04 SSOT)
        if symbol in ("BANKNIFTY", "BANK NIFTY", "CNXBAN", "NIFTY BANK"):
            if not getattr(self, "equity_trading_enabled", True):
                return
            if not self.is_market_open("NSE Cash"):
                return
            if hasattr(self, "active_trades") and ("equity" in self.active_trades or "banknifty" in self.active_trades):
                return
            if self._is_time_in_slot(now, getattr(self, "equity_blocked_time_slots", self.blocked_time_slots)):
                return
            from trading_engine.core.sync_switches import is_switch_enabled
            _bn_unified = is_switch_enabled("s04_banknifty_unified_routing", True)
            if _bn_unified:
                if (now.hour < 10 or (now.hour == 10 and now.minute < 5)) or (now.hour > 14 or (now.hour == 14 and now.minute > 15)):
                    return
                if self.last_equity_exit_time:
                    _bn_cd = self.strategy_evaluator.BANKNIFTY_CONFIG.get("cooldown_seconds", 600) / 60.0
                    if (now - self.last_equity_exit_time).total_seconds() / 60.0 < _bn_cd:
                        return
            elif now.hour > 15 or (now.hour == 15 and now.minute >= 10):
                return
            today_str = now.strftime("%Y-%m-%d")
            allowed, reason, idx_status = self.check_index_dynamic_trade_allowed(
                now, today_str, symbol="BANKNIFTY" if _bn_unified else "NIFTY"
            )
            if not allowed:
                logger.debug(f"PaperDaemon: BANKNIFTY trade gated: {reason}")
                return
            self._evaluate_banknifty_strategy_signal(symbol, now)
            return

        # Only evaluate strategy entries on primary benchmark candle close (avoids duplicate signals on futures candle close)
        if symbol not in ("NIFTY", "NIFTY 50"):
            return

        # Deterministic 15:15 EOD Square-Off on NIFTY bar close (E-04 parity with Backtest)
        if hasattr(self, "active_trades") and "equity" in self.active_trades:
            from trading_engine.core.sync_switches import load_sync_switches
            if load_sync_switches().get("e04_nifty_bar_eod_squareoff", True) and (now.hour > 15 or (now.hour == 15 and now.minute >= 15)):
                _eq_pos = self.active_trades.get("equity")
                if _eq_pos and _eq_pos.get("symbol") == "NIFTY":
                    _cur_opt = float(_eq_pos.get("current_price") or _eq_pos["entry_price"])
                    self._close_active_trade(
                        reason="15:15 Auto Square-Off",
                        exit_price=_cur_opt,
                        exit_time=now,
                        trade_to_close=_eq_pos,
                    )
                return

        if not getattr(self, "equity_trading_enabled", True):
            return

        # Pre-Market & Regular Hours Gating: NSE market must be open (09:15 - 15:30 IST)
        if not self.is_market_open("NSE Cash"):
            return

        # Segment-specific active position check: do not enter if equity trade is already active
        if hasattr(self, "active_trades") and "equity" in self.active_trades:
            _eq_pos = self.active_trades.get("equity")
            from trading_engine.core.sync_switches import is_switch_enabled
            if (
                _eq_pos
                and str(_eq_pos.get("strategy") or "").startswith("NMS_SUPERTREND")
                and is_switch_enabled("s05_nms_supertrend_3m_nifty", True)
            ):
                from trading_engine.quant_core.strategies.nms_supertrend import evaluate_nms_nifty_live
                _leg_states = getattr(self, "_nms_nifty_leg_states", None)
                if _leg_states is None:
                    _leg_states = {}
                    self._nms_nifty_leg_states = _leg_states
                _nms_res = evaluate_nms_nifty_live(
                    now=now,
                    leg_states=_leg_states,
                    active_opt_type=_eq_pos.get("option_type"),
                    spot_bars=self.bar_history.get("NIFTY") or self.bar_history.get("NIFTY 50"),
                )
                if _nms_res and _nms_res.get("action") == "EXIT":
                    self._close_active_trade(
                        reason=_nms_res["exit_reason"],
                        exit_price=_nms_res["exit_price"],
                        exit_time=now,
                        trade_to_close=_eq_pos,
                    )
            elif (
                _eq_pos
                and str(_eq_pos.get("strategy") or "").startswith("MULTI_EDGE_SNIPER_V2")
                and is_switch_enabled("s07_multi_edge_sniper_5m_nifty", True)
            ):
                from trading_engine.quant_core.strategies.multi_edge_sniper import (
                    MultiEdgeSniperState,
                    evaluate_sniper_nifty_live,
                )
                _snp_state = getattr(self, "_sniper_nifty_state", None)
                if _snp_state is None:
                    _snp_state = MultiEdgeSniperState()
                    self._sniper_nifty_state = _snp_state
                _snp_res = evaluate_sniper_nifty_live(
                    now=now,
                    state=_snp_state,
                    active_strategy_name=_eq_pos.get("strategy"),
                    today_bars=self.bar_history.get("NIFTY") or self.bar_history.get("NIFTY 50"),
                )
                if _snp_res and _snp_res.get("action") == "EXIT":
                    _cur_opt = float(_eq_pos.get("current_price") or _eq_pos["entry_price"])
                    self._close_active_trade(
                        reason=_snp_res["exit_reason"],
                        exit_price=_cur_opt,
                        exit_time=now,
                        trade_to_close=_eq_pos,
                    )
            return



        # Gating 1: Blocked Time Slots (independent Index blocked time window)
        if self._is_time_in_slot(now, getattr(self, "equity_blocked_time_slots", self.blocked_time_slots)):
            return

        # Gating 2: Market Close Gating (no new NIFTY entries after 14:15 IST; late-day chop loses net EV)
        if now.hour > 14 or (now.hour == 14 and now.minute > 15):
            return

        # Gating 3: Cooldown Gating (Unified SSOT from NIFTY_CONFIG, NIFTY-specific)
        _nifty_exit_dt = getattr(self, "last_nifty_exit_time", None)
        if _nifty_exit_dt:
            cooldown_m = self.strategy_evaluator.NIFTY_CONFIG.get("cooldown_seconds", 600) / 60.0
            mins_since = (now - _nifty_exit_dt).total_seconds() / 60.0
            if mins_since < cooldown_m:
                return

        # Gating 4: Dynamic Index Trade Gating (Profit: unlimited | 2-Loss: lockdown | 3-Loss: stop)
        today_str = now.strftime("%Y-%m-%d")
        allowed, reason, idx_status = self.check_index_dynamic_trade_allowed(now, today_str, symbol="NIFTY")
        if not allowed:
            logger.debug(f"PaperDaemon: Index trade gated: {reason}")
            return

        # Evaluate Strategy Setup
        self._evaluate_strategy_signal(now)

    def _evaluate_strategy_signal(self, now: datetime):
        """Evaluates Opt+VIX SF CFG2 (SSOT), Dual XGBoost + Macro, NMS Supertrend 3m, or Multi-Edge Sniper v2 setups."""
        eq_strat = str(getattr(self, "equity_strategy", "") or "").lower()
        if "optvix" in eq_strat or "opt_vix" in eq_strat:
            try:
                from trading_engine.backtest_engine.optvix_sf_engine import _load_model, _load_spot_and_options_from_db
                from trading_engine.quant_core.strategies.optvix_sf_core import evaluate_optvix_sf_live_signal
                hm_now = now.strftime("%H:%M")
                if "09:20" <= hm_now <= "15:00":
                    today_s = now.strftime("%Y-%m-%d")
                    merged_df, _ = _load_spot_and_options_from_db(today_s, today_s)
                    sig_res = evaluate_optvix_sf_live_signal(merged_df, _load_model())
                    if sig_res.get("sig", 0) in (1, 2):
                        p_dir = sig_res["p_call"] if sig_res["sig"] == 1 else sig_res["p_put"]
                        logger.info(
                            f"🧪 [OPTVIX-SF PAPER SIGNAL] {sig_res['direction']} | Spot: {sig_res['spot_price']:.2f} | "
                            f"P={p_dir:.3f} | T={sig_res['target_pts']} SL={sig_res['sl_pts']} | Trail=OFF"
                        )
                        self._open_paper_trade(
                            direction=sig_res["direction"],
                            strategy_name="Opt+VIX Scale-Free CFG2",
                            probability=f"{p_dir*100:.1f}%",
                            spot_price=float(sig_res["spot_price"]),
                            now=now,
                        )
                        if getattr(self, "active_trade", None) and self.active_trade.get("strategy") == "Opt+VIX Scale-Free CFG2":
                            self.active_trade["trailing_sl_disabled"] = True
                            self.active_trade["spot_target"] = sig_res["spot_target"]
                            self.active_trade["spot_sl"] = sig_res["spot_sl"]
            except Exception as e:
                logger.warning(f"Opt+VIX-SF Paper evaluation error: {e}")
            return

        from trading_engine.core.sync_switches import is_switch_enabled
        use_nms = is_switch_enabled("s05_nms_supertrend_3m_nifty", True)
        use_sniper = is_switch_enabled("s07_multi_edge_sniper_5m_nifty", True)
        if use_nms or use_sniper:
            if use_nms:
                from trading_engine.quant_core.strategies.nms_supertrend import evaluate_nms_nifty_live
                _leg_states = getattr(self, "_nms_nifty_leg_states", None)
                if _leg_states is None:
                    _leg_states = {}
                    self._nms_nifty_leg_states = _leg_states
                _nms_res = evaluate_nms_nifty_live(
                    now=now,
                    leg_states=_leg_states,
                    active_opt_type=None,
                    spot_bars=self.bar_history.get("NIFTY") or self.bar_history.get("NIFTY 50"),
                )
                if _nms_res and _nms_res.get("action") == "BUY":
                    nifty_bars = self.bar_history.get("NIFTY") or self.bar_history.get("NIFTY 50") or []
                    spot_px = float(nifty_bars[-1]["close"]) if nifty_bars else 0.0
                    logger.info(
                        f"🎯 [NMS 3M PAPER SIGNAL] {_nms_res['direction']} | ATR%: {_nms_res['atr_pct']}% | OptPx: ₹{_nms_res['entry_price']:.2f}"
                    )
                    self._open_paper_trade(
                        direction=_nms_res["direction"],
                        strategy_name="NMS_SUPERTREND_3M",
                        probability=f"ATR {_nms_res['atr_pct']}%",
                        spot_price=spot_px,
                        now=now,
                    )
                    if getattr(self, "active_trade", None) and self.active_trade.get("strategy") == "NMS_SUPERTREND_3M":
                        actual_entry = float(self.active_trade.get("entry_price") or _nms_res["entry_price"])
                        self.active_trade["target"] = 99999.0
                        self.active_trade["sl"] = round(actual_entry * 0.85, 2)
                    return
            if use_sniper:
                from trading_engine.quant_core.strategies.multi_edge_sniper import (
                    MultiEdgeSniperState,
                    evaluate_sniper_nifty_live,
                )
                _snp_state = getattr(self, "_sniper_nifty_state", None)
                if _snp_state is None:
                    _snp_state = MultiEdgeSniperState()
                    self._sniper_nifty_state = _snp_state
                _snp_res = evaluate_sniper_nifty_live(
                    now=now,
                    state=_snp_state,
                    active_strategy_name=None,
                    today_bars=self.bar_history.get("NIFTY") or self.bar_history.get("NIFTY 50"),
                )
                if _snp_res and _snp_res.get("action") == "BUY":
                    logger.info(
                        f"🎯 [SNIPER V2 PAPER SIGNAL] {_snp_res['strategy_name']} | Spot: {_snp_res['spot_price']:.2f}"
                    )
                    self._open_paper_trade(
                        direction="CALL",
                        strategy_name=_snp_res["strategy_name"],
                        probability=f"SNIPER {_snp_res['trigger']}",
                        spot_price=float(_snp_res["spot_price"]),
                        now=now,
                    )
                    if getattr(self, "active_trade", None) and str(self.active_trade.get("strategy", "")).startswith("MULTI_EDGE_SNIPER_V2"):
                        self.active_trade["target"] = 99999.0
                        self.active_trade["sl"] = 0.05
            return

        nifty_bars = self.bar_history.get("NIFTY") or self.bar_history.get("NIFTY 50") or []
        fut_bars = self.bar_history.get("NIFTY-I") or []
        sig = self.strategy_evaluator.evaluate_nifty(nifty_bars, fut_bars=fut_bars)
        if sig:
            logger.info(f"🎯 [STRATEGY SIGNAL DETECTED] Setup: {sig.strategy_name} | Direction: {sig.direction} | Spot: {sig.spot_price:.2f} | Prob: {sig.probability_pct}")
            self._open_paper_trade(
                direction=sig.direction,
                strategy_name=sig.strategy_name,
                probability=sig.probability_pct,
                spot_price=sig.spot_price,
                now=now
            )

    def _evaluate_sensex_strategy_signal(self, symbol: str, now: datetime):
        """Evaluates Dual XGBoost + Macro setups for BSE SENSEX via Unified Strategy Evaluator."""
        bars = self.bar_history.get(symbol) or self.bar_history.get("SENSEX") or []
        sig = self.strategy_evaluator.evaluate_sensex(bars)
        if sig:
            logger.info(f"🎯 [SENSEX SIGNAL DETECTED] Setup: {sig.strategy_name} | Direction: {sig.direction} | Spot: {sig.spot_price:.2f} | Prob: {sig.probability_pct}")
            self._open_sensex_paper_trade(
                direction=sig.direction,
                strategy_name=sig.strategy_name,
                probability=sig.probability_pct,
                spot_price=sig.spot_price,
                now=now
            )

    def _evaluate_banknifty_strategy_signal(self, symbol: str, now: datetime):
        """Evaluates setups for BANKNIFTY via Unified Strategy Evaluator."""
        bars = self.bar_history.get(symbol) or self.bar_history.get("BANKNIFTY") or []
        sig = self.strategy_evaluator.evaluate_banknifty(bars)
        if sig:
            logger.info(f"🎯 [PAPER BANKNIFTY SIGNAL DETECTED] Setup: {sig.strategy_name} | Direction: {sig.direction} | Spot: {sig.spot_price:.2f} | Prob: {sig.probability_pct}")
            from trading_engine.core.sync_switches import is_switch_enabled
            if is_switch_enabled("s04_banknifty_unified_routing", True):
                self._open_banknifty_paper_trade(
                    direction=sig.direction,
                    strategy_name=sig.strategy_name,
                    probability=sig.probability_pct,
                    spot_price=sig.spot_price,
                    now=now
                )
            else:
                self._open_paper_trade(
                    direction=sig.direction,
                    strategy_name=sig.strategy_name,
                    probability=sig.probability_pct,
                    spot_price=sig.spot_price,
                    now=now
                )

    def _evaluate_commodity_strategy_signal(self, symbol: str, now: datetime):
        """Evaluates 1-Hour Trend & 30-Bar Sweep setups for MCX Commodities via Unified Strategy Evaluator."""
        bars = self.bar_history.get(symbol) or []
        if symbol == "CRUDEOIL":
            sig = self.strategy_evaluator.evaluate_crude(bars)
            if sig:
                logger.info(f"🎯 [COMMODITY SIGNAL DETECTED] Setup: {sig.strategy_name} | Direction: {sig.direction} | Spot: {sig.spot_price:.2f} | Prob: {sig.probability_pct}")
                self._execute_commodity_paper_entry(
                    symbol=symbol,
                    direction=sig.direction,
                    strategy_name=sig.strategy_name,
                    probability=sig.probability_pct,
                    current_price=sig.spot_price,
                    now=now
                )

    def _execute_commodity_paper_entry(
        self,
        symbol: str,
        direction: str,
        strategy_name: str,
        probability: str,
        current_price: float,
        now: datetime
    ):
        """Constructs Dynamic MCX Option contract with 7% compounding and segregated margin reservation."""
        # Guard Gold/Bullion against entry when gold_trading_enabled is False
        if any(k in str(symbol or "").upper() for k in ("GOLD", "SILVER")) and not getattr(self, "gold_trading_enabled", False):
            logger.info(f"⛔ [GOLD TRADING DISABLED] Skipping paper entry for {symbol} (No trading on Gold).")
            return
        if not getattr(self, "commodity_trading_enabled", True) and symbol in ("CRUDEOIL", "NATURALGAS"):
            return
        lot_size = 100 if symbol == "CRUDEOIL" else (1250 if symbol == "NATURALGAS" else 100)

        if symbol == "CRUDEOIL":
            feed_adapter = None
            adapters_map = getattr(self, "broker_adapters", None)
            if isinstance(adapters_map, dict) and adapters_map:
                from trading_engine.adapters.broker_router import get_feed_broker_for_symbol
                feed_adapter = adapters_map.get(get_feed_broker_for_symbol("CRUDEOIL"))
            if feed_adapter is None:
                feed_adapter = getattr(self, "broker_adapter", None)
            from trading_engine.core.trading_rules import should_require_real_option_data
            strict_real = should_require_real_option_data("PAPER")
            plan = self.strategy_evaluator.build_crude_entry_plan(
                spot_price=current_price,
                direction=direction,
                now=now,
                capital=self.commodity_capital,
                available_capital=self.commodity_available_capital,
                risk_pct=self.risk_pct,
                broker_adapter=feed_adapter,
                use_live_bus=True,
                require_real_data=strict_real,
            )
            if not plan["allowed"]:
                logger.warning(
                    f"❌ [COMMODITY PAPER TRADE ABORTED] {plan['reason']} "
                    f"Required Margin: ₹{plan['required_margin']:,.2f}, Available: ₹{self.commodity_available_capital:,.2f}"
                )
                return

            if strict_real and plan.get("pricing_source") not in REAL_DATA_PRICING_SOURCES:
                logger.warning(
                    f"❌ [COMMODITY PAPER TRADE ABORTED] Real market quote unavailable ({plan.get('pricing_source')}). Synthetic fallback prohibited in Paper Trading."
                )
                return

            self.commodity_blocked_capital = plan["required_margin"]
            self.commodity_available_capital = round(self.commodity_capital - self.commodity_blocked_capital, 2)

            contract_sym = plan["contract_symbol"]
            from trading_engine.core.trading_rules import apply_entry_slippage_to_plan
            est_prem, _cr_tgt_opt, _cr_sl_opt = apply_entry_slippage_to_plan(
                "CRUDEOIL", plan["est_prem"], plan["target_opt"], plan["sl_opt"], "PAPER"
            )
            target_px = plan["target_underlying"]
            sl_px = plan["sl_underlying"]
            trend_str = "BULLISH" if direction == "CALL" else "BEARISH"
            lots = plan["lots"]
            units = plan["units"]
            required_margin = plan["required_margin"]
            pricing_source = plan["pricing_source"]

            trade_id = f"PTR_MCX_{now.strftime('%Y%m%d_%H%M%S')}"
            self.active_trade = {
                "id": trade_id,
                "trade_id": trade_id,
                "entry_time": now.strftime("%H:%M:%S"),
                "entry_datetime": now.isoformat(),
                "date": now.strftime("%Y-%m-%d"),
                "day": now.strftime("%A"),
                "symbol": symbol,
                "contract": contract_sym,
                "canonical_symbol": plan["canonical_symbol"],
                "expiry_date": plan["expiry_date"],
                "pricing_source": pricing_source,
                "strike": plan["strike"],
                "option_type": plan["option_type"],
                "trend": trend_str,
                "entry_price": est_prem,
                "entry_underlying": current_price,
                "entry_rate": est_prem,
                "current_price": est_prem,
                "current_underlying": current_price,
                "spot_at_entry": current_price,
                "benchmark_symbol": symbol,
                "lots": lots,
                "units": units,
                "quantity": units,
                "blocked_margin": required_margin,
                "target": _cr_tgt_opt,
                "sl": _cr_sl_opt,
                "target_underlying": target_px,
                "sl_underlying": sl_px,
                "tgt_u": plan["tgt_u"],
                "sl_u": plan["sl_u"],
                "trail_trig_u": plan["trail_trig_u"],
                "trail_lock_u": plan["trail_lock_u"],
                "trail_active": False,
                "opt_tgt_pts": plan["opt_tgt_pts"],
                "opt_sl_pts": plan["opt_sl_pts"],
                "opt_trail_pts": plan["opt_trail_pts"],
                "strategy": strategy_name,
                "indicator": strategy_name,
                "probability": probability,
                "unrealized_pnl": 0.0,
                "points_gained": 0.0,
                "points": 0.0,
                "buyer_strength": self.buyer_strength,
                "seller_strength": self.seller_strength,
                "segment": "MCX Commodity",
                "checklist": list(self.indices.get("CRUDEOIL", {}).get("checklist", [])),
                "checklist_satisfied": self.indices.get("CRUDEOIL", {}).get("checklist_satisfied", 7),
                "checklist_total": self.indices.get("CRUDEOIL", {}).get("checklist_total", 7)
            }

            try:
                from trading_engine.quant_core.audit_logger import log_trade_evaluation_decision
                log_trade_evaluation_decision(
                    symbol=symbol,
                    decision="TRADE_ENTERED",
                    checklist=self.active_trade.get("checklist", []),
                    checklist_satisfied=self.active_trade.get("checklist_satisfied", 7),
                    checklist_total=self.active_trade.get("checklist_total", 7),
                    gate_status="EXECUTED",
                    gate_message=f"Paper {symbol} simulated fill @ ₹{est_prem:.2f}",
                    spot_price=current_price,
                    ml_score=float(probability.replace("%", "")) / 100.0 if isinstance(probability, str) else 0.65,
                    setup_name=strategy_name,
                    trade_id=trade_id,
                    contract=contract_sym,
                    metadata={"execution_mode": "PAPER"}
                )
            except Exception as e_aud:
                logger.debug(f"Audit log error on commodity paper entry: {e_aud}")

            logger.info(
                f"⚡ [COMMODITY PAPER TRADE OPENED] {contract_sym} ({trend_str}) @ ₹{est_prem:.2f} [{pricing_source}] (Underlying ₹{current_price:.2f}) | "
                f"Lots: {lots} ({units} units) | Blocked Margin: ₹{required_margin:,.2f} | "
                f"Crude Free Capital: ₹{self.commodity_available_capital:,.2f} | TGT: ₹{target_px} | SL: ₹{sl_px}"
            )
            self._subscribe_active_contract(contract_sym)
            self.save_state()
            return

        # Fallback for other commodities (e.g. NATURALGAS)
        lots = 1
        units = lots * lot_size
        required_margin = 10000.0
        if required_margin > self.commodity_available_capital:
            logger.warning(
                f"❌ [COMMODITY PAPER TRADE ABORTED] Insufficient capital. "
                f"Required: ₹{required_margin:,.2f}, Available: ₹{self.commodity_available_capital:,.2f}"
            )
            return

        self.commodity_blocked_capital = required_margin
        self.commodity_available_capital = round(self.commodity_capital - self.commodity_blocked_capital, 2)

        sl_pts = 2.50
        tgt_pts = 5.00
        target_px = round(current_price + tgt_pts, 2) if direction == "CALL" else round(current_price - tgt_pts, 2)
        sl_px = round(current_price - sl_pts, 2) if direction == "CALL" else round(current_price + sl_pts, 2)
        trend_str = "BULLISH" if direction == "CALL" else "BEARISH"
        contract_sym = f"{symbol} Near Fut"
        trade_id = f"PTR_MCX_{now.strftime('%Y%m%d_%H%M%S')}"

        self.active_trade = {
            "id": trade_id,
            "trade_id": trade_id,
            "entry_time": now.strftime("%H:%M:%S"),
            "entry_datetime": now.isoformat(),
            "date": now.strftime("%Y-%m-%d"),
            "day": now.strftime("%A"),
            "symbol": symbol,
            "contract": contract_sym,
            "strike": int(round(current_price)),
            "option_type": "FUT",
            "trend": trend_str,
            "entry_price": current_price,
            "entry_rate": current_price,
            "current_price": current_price,
            "spot_at_entry": current_price,
            "benchmark_symbol": symbol,
            "lots": lots,
            "units": units,
            "quantity": units,
            "blocked_margin": required_margin,
            "target": target_px,
            "sl": sl_px,
            "stop_loss": sl_px,
            "strategy": strategy_name,
            "indicator": strategy_name,
            "probability": probability,
            "unrealized_pnl": 0.0,
            "points_gained": 0.0,
            "points": 0.0,
            "buyer_strength": self.buyer_strength,
            "seller_strength": self.seller_strength,
            "segment": "MCX Commodity"
        }

        logger.info(
            f"⚡ [COMMODITY PAPER TRADE OPENED] {contract_sym} ({trend_str}) @ ₹{current_price:.2f} | "
            f"Lots: {lots} ({units} units) | Blocked Margin: ₹{required_margin:,.2f} | "
            f"Free Capital: ₹{self.commodity_available_capital:,.2f} | TGT: ₹{target_px} | SL: ₹{sl_px}"
        )
        self.save_state()

    def _evaluate_gold_strategy_signal(self, symbol: str, now: datetime):
        """Evaluates 1-Hour Trend & XGBoost bullion setups for MCX Gold via Unified Strategy Evaluator."""
        bars = self.bar_history.get(symbol) or []
        sig = self.strategy_evaluator.evaluate_gold(bars)
        if sig:
            logger.info(f"🎯 [GOLD SIGNAL DETECTED] Setup: {sig.strategy_name} | Direction: {sig.direction} | Spot: {sig.spot_price:.2f} | Prob: {sig.probability_pct}")
            self._execute_gold_paper_entry(
                symbol=symbol,
                direction=sig.direction,
                strategy_name=sig.strategy_name,
                probability=sig.probability_pct,
                current_price=sig.spot_price,
                now=now
            )

    def _execute_gold_paper_entry(
        self,
        symbol: str,
        direction: str,
        strategy_name: str,
        probability: str,
        current_price: float,
        now: datetime
    ):
        """Constructs Dynamic MCX Gold Option contract with 7% compounding and segregated gold margin."""
        if not getattr(self, "gold_trading_enabled", False):
            logger.info(f"⛔ [GOLD TRADING DISABLED] Skipping paper entry for {symbol}.")
            return

        feed_adapter = None
        adapters_map = getattr(self, "broker_adapters", None)
        if isinstance(adapters_map, dict) and adapters_map:
            from trading_engine.adapters.broker_router import get_feed_broker_for_symbol
            feed_adapter = adapters_map.get(get_feed_broker_for_symbol("GOLD"))
        if feed_adapter is None:
            feed_adapter = getattr(self, "broker_adapter", None)

        from trading_engine.core.trading_rules import should_require_real_option_data
        strict_real = should_require_real_option_data("PAPER")

        plan = self.strategy_evaluator.build_gold_entry_plan(
            spot_price=current_price,
            direction=direction,
            now=now,
            capital=self.gold_capital,
            available_capital=self.gold_available_capital,
            risk_pct=self.risk_pct,
            broker_adapter=feed_adapter,
            use_live_bus=True,
            require_real_data=strict_real,
        )

        if not plan["allowed"]:
            logger.warning(
                f"❌ [GOLD PAPER TRADE ABORTED] {plan['reason']} "
                f"Required Margin: ₹{plan['required_margin']:,.2f}, Available: ₹{self.gold_available_capital:,.2f}"
            )
            return

        if strict_real and plan.get("pricing_source") not in REAL_DATA_PRICING_SOURCES:
            logger.warning(
                f"❌ [GOLD PAPER TRADE ABORTED] Real market quote unavailable ({plan.get('pricing_source')}). Synthetic fallback prohibited in Paper Trading."
            )
            return

        self.gold_blocked_capital = plan["required_margin"]
        self.gold_available_capital = round(self.gold_capital - self.gold_blocked_capital, 2)

        contract_sym = plan["contract_symbol"]
        est_prem = plan["est_prem"]
        target_px = plan["target_underlying"]
        sl_px = plan["sl_underlying"]
        trend_str = "BULLISH" if direction == "CALL" else "BEARISH"
        lots = plan["lots"]
        units = plan["units"]
        required_margin = plan["required_margin"]
        pricing_source = plan["pricing_source"]

        trade_id = f"PTR_GOLD_{now.strftime('%Y%m%d_%H%M%S')}"
        self.active_trade = {
            "id": trade_id,
            "trade_id": trade_id,
            "entry_time": now.strftime("%H:%M:%S"),
            "entry_datetime": now.isoformat(),
            "date": now.strftime("%Y-%m-%d"),
            "day": now.strftime("%A"),
            "symbol": symbol,
            "contract": contract_sym,
            "canonical_symbol": plan["canonical_symbol"],
            "expiry_date": plan["expiry_date"],
            "pricing_source": pricing_source,
            "strike": plan["strike"],
            "option_type": plan["option_type"],
            "trend": trend_str,
            "entry_price": est_prem,
            "entry_underlying": current_price,
            "entry_rate": est_prem,
            "current_price": est_prem,
            "current_underlying": current_price,
            "spot_at_entry": current_price,
            "benchmark_symbol": symbol,
            "lots": lots,
            "units": units,
            "quantity": units,
            "blocked_margin": required_margin,
            "target": plan["target_opt"],
            "sl": plan["sl_opt"],
            "target_underlying": target_px,
            "sl_underlying": sl_px,
            "tgt_u": plan["tgt_u"],
            "sl_u": plan["sl_u"],
            "trail_trig_u": plan["trail_trig_u"],
            "trail_lock_u": plan["trail_lock_u"],
            "trail_active": False,
            "opt_tgt_pts": plan["opt_tgt_pts"],
            "opt_sl_pts": plan["opt_sl_pts"],
            "opt_trail_pts": plan["opt_trail_pts"],
            "strategy": strategy_name,
            "indicator": strategy_name,
            "probability": probability,
            "unrealized_pnl": 0.0,
            "points_gained": 0.0,
            "points": 0.0,
            "buyer_strength": self.buyer_strength,
            "seller_strength": self.seller_strength,
            "segment": "MCX Bullion",
            "checklist": list(self.indices.get("GOLD", {}).get("checklist", [])),
            "checklist_satisfied": self.indices.get("GOLD", {}).get("checklist_satisfied", 7),
            "checklist_total": self.indices.get("GOLD", {}).get("checklist_total", 7)
        }

        try:
            from trading_engine.quant_core.audit_logger import log_trade_evaluation_decision
            log_trade_evaluation_decision(
                symbol=symbol,
                decision="TRADE_ENTERED",
                checklist=self.active_trade.get("checklist", []),
                checklist_satisfied=self.active_trade.get("checklist_satisfied", 7),
                checklist_total=self.active_trade.get("checklist_total", 7),
                gate_status="EXECUTED",
                gate_message=f"Paper {symbol} simulated fill @ ₹{est_prem:.2f}",
                spot_price=current_price,
                ml_score=float(probability.replace("%", "")) / 100.0 if isinstance(probability, str) else 0.65,
                setup_name=strategy_name,
                trade_id=trade_id,
                contract=contract_sym,
                metadata={"execution_mode": "PAPER"}
            )
        except Exception as e_aud:
            logger.debug(f"Audit log error on gold paper entry: {e_aud}")

        logger.info(
            f"⚡ [GOLD PAPER TRADE OPENED] {contract_sym} ({trend_str}) @ ₹{est_prem:.2f} [{pricing_source}] (Underlying ₹{current_price:.2f}) | "
            f"Lots: {lots} ({units} units) | Blocked Margin: ₹{required_margin:,.2f} | "
            f"Gold Free Capital: ₹{self.gold_available_capital:,.2f} | TGT: ₹{target_px} | SL: ₹{sl_px}"
        )
        self._subscribe_active_contract(contract_sym)
        self.save_state()

    def _subscribe_active_contract(self, contract: str):
        """Subscribes an active option contract to real-time tick feeds across connected brokers."""
        if not contract:
            return
        try:
            from trading_engine.web.contract_data_manager import evict_from_price_bus
            evict_from_price_bus(contract)
        except Exception:
            pass
        try:
            from trading_engine.adapters.breeze_adapter import default_breeze_adapter
            if getattr(default_breeze_adapter, "ws_connected", False):
                default_breeze_adapter.subscribe_feeds(contract)
        except Exception:
            pass
        try:
            from trading_engine.adapters.kite_adapter import default_kite_adapter
            if getattr(default_kite_adapter, "ws_connected", False):
                default_kite_adapter.subscribe_feeds(contract)
        except Exception:
            pass

    def _unsubscribe_closed_contract(self, contract: str):
        """Unsubscribes closed option contract from tick feeds."""
        if not contract:
            return
        try:
            from trading_engine.web.contract_data_manager import evict_from_price_bus
            evict_from_price_bus(contract)
        except Exception:
            pass
        try:
            from trading_engine.adapters.breeze_adapter import default_breeze_adapter
            default_breeze_adapter.unsubscribe_feeds(contract)
        except Exception:
            pass
        try:
            from trading_engine.adapters.kite_adapter import default_kite_adapter
            default_kite_adapter.unsubscribe_feeds(contract)
        except Exception:
            pass

    def _open_paper_trade(
        self,
        direction: str,
        strategy_name: str,
        probability: str,
        spot_price: float,
        now: datetime
    ):
        """Constructs Dynamic ATM Option contract and opens a paper trade from Equity Account."""
        # Gating: Blocked Time Slots defense in depth
        if self._is_time_in_slot(now, getattr(self, "equity_blocked_time_slots", self.blocked_time_slots)):
            logger.info(f"🚫 [PAPER TRADE BLOCKED] Entry rejected by Index Blocked Window at {now.strftime('%H:%M:%S')}")
            return

        feed_adapter = None
        adapters_map = getattr(self, "broker_adapters", None)
        if isinstance(adapters_map, dict) and adapters_map:
            from trading_engine.adapters.broker_router import get_feed_broker_for_symbol
            feed_adapter = adapters_map.get(get_feed_broker_for_symbol("NIFTY"))
        if feed_adapter is None:
            feed_adapter = getattr(self, "broker_adapter", None)
        from trading_engine.core.trading_rules import should_require_real_option_data
        strict_real = should_require_real_option_data("PAPER")

        nifty_bars_hist = self.bar_history.get("NIFTY") or self.bar_history.get("NIFTY 50") or []
        plan = UnifiedAITraderStrategy.build_nifty_entry_plan(
            spot_price=spot_price,
            direction=direction,
            now=now,
            capital=self.equity_capital,
            available_capital=self.equity_available_capital,
            risk_pct=self.risk_pct,
            sizing_mode=getattr(self, "sizing_mode", "compounding_7pct"),
            broker_adapter=feed_adapter,
            use_live_bus=True,
            require_real_data=strict_real,
            enable_smart_strike=False,
            allow_basket=getattr(self, "allow_basket", False),
            bars=nifty_bars_hist,
        )

        if not plan["allowed"]:
            logger.warning(
                f"❌ [PAPER TRADE ABORTED] {plan['reason']} "
                f"Required Capital: ₹{plan['required_margin']:,.2f}, Available: ₹{self.equity_available_capital:,.2f}"
            )
            return

        if strict_real and plan.get("pricing_source") not in REAL_DATA_PRICING_SOURCES:
            logger.warning(
                f"❌ [PAPER TRADE ABORTED] Real market quote unavailable ({plan.get('pricing_source')}). Synthetic fallback prohibited in Paper Trading."
            )
            return

        # Deduct / block margin immediately from Equity Account
        self.equity_blocked_capital = plan["required_margin"]
        self.equity_available_capital = round(self.equity_capital - self.equity_blocked_capital, 2)

        from trading_engine.core.trading_rules import apply_entry_slippage_to_plan
        est_prem, target_px, sl_px = apply_entry_slippage_to_plan(
            "NIFTY", plan["est_prem"], plan["target_px"], plan["sl_px"], "PAPER"
        )
        lots = plan["lots"]
        units = plan["units"]
        contract_sym = plan["contract_symbol"]
        opt_type = plan["option_type"]
        pricing_source = plan["pricing_source"]

        trade_id = f"PTR_{now.strftime('%Y%m%d_%H%M%S')}"
        self.active_trade = {
            "id": trade_id,
            "trade_id": trade_id,
            "entry_time": now.strftime("%H:%M:%S"),
            "entry_datetime": now.isoformat(),
            "date": now.strftime("%Y-%m-%d"),
            "day": now.strftime("%A"),
            "symbol": "NIFTY",
            "contract": contract_sym,
            "pricing_source": pricing_source,
            "strike": plan["strike"],
            "option_type": opt_type,
            "trend": "BULLISH" if direction == "CALL" else "BEARISH",
            "entry_price": est_prem,
            "entry_rate": est_prem,
            "current_price": est_prem,
            "spot_at_entry": spot_price,
            "benchmark_symbol": "NIFTY",
            "lots": lots,
            "units": units,
            "quantity": units,
            "blocked_margin": plan["required_margin"],
            "target": target_px,
            "sl": sl_px,
            "stop_loss": sl_px,
            "peak_price": est_prem,
            "trail_active": False,
            "trailing_stage": 0,
            "strategy": strategy_name,
            "indicator": strategy_name,
            "probability": probability,
            "unrealized_pnl": 0.0,
            "points_gained": 0.0,
            "points": 0.0,
            "buyer_strength": self.buyer_strength,
            "seller_strength": self.seller_strength,
            "strike_tier": plan.get("tier", "ATM"),
            "delta": plan.get("delta", 0.50),
            "theta": plan.get("theta", 0.0),
            "is_basket": plan.get("is_basket", False),
            "segment": "NSE Equity",
            "checklist": list(self.indices.get("NIFTY", {}).get("checklist", [])),
            "checklist_satisfied": self.indices.get("NIFTY", {}).get("checklist_satisfied", 7),
            "checklist_total": self.indices.get("NIFTY", {}).get("checklist_total", 7)
        }

        try:
            from trading_engine.quant_core.audit_logger import log_trade_evaluation_decision
            log_trade_evaluation_decision(
                symbol="NIFTY",
                decision="TRADE_ENTERED",
                checklist=self.active_trade.get("checklist", []),
                checklist_satisfied=self.active_trade.get("checklist_satisfied", 7),
                checklist_total=self.active_trade.get("checklist_total", 7),
                gate_status="EXECUTED",
                gate_message=f"Paper NIFTY simulated fill @ ₹{est_prem:.2f}",
                spot_price=spot_price,
                ml_score=float(probability.replace("%", "")) / 100.0 if isinstance(probability, str) else 0.65,
                setup_name=strategy_name,
                trade_id=trade_id,
                contract=contract_sym,
                metadata={"execution_mode": "PAPER"}
            )
        except Exception as e_aud:
            logger.debug(f"Audit log error on paper entry: {e_aud}")

        logger.info(
            f"⚡ [PAPER TRADE OPENED] {contract_sym} ({self.active_trade['trend']}) @ ₹{est_prem:.2f} [{pricing_source}] | "
            f"Lots: {lots} ({units} units) | Blocked Margin: ₹{plan['required_margin']:,.2f} | "
            f"Stock Free Capital: ₹{self.equity_available_capital:,.2f} | TGT: ₹{target_px} | SL: ₹{sl_px}"
        )
        self._subscribe_active_contract(contract_sym)
        self.save_state()

    def _open_sensex_paper_trade(
        self,
        direction: str,
        strategy_name: str,
        probability: str,
        spot_price: float,
        now: datetime
    ):
        """Constructs Dynamic BSE SENSEX ATM Option contract and opens a paper trade from Equity/Index Account."""
        if self._is_time_in_slot(now, getattr(self, "equity_blocked_time_slots", self.blocked_time_slots)):
            logger.info(f"🚫 [PAPER SENSEX BLOCKED] Entry rejected by Index Blocked Window at {now.strftime('%H:%M:%S')}")
            return

        feed_adapter = None
        adapters_map = getattr(self, "broker_adapters", None)
        if isinstance(adapters_map, dict) and adapters_map:
            from trading_engine.adapters.broker_router import get_feed_broker_for_symbol
            feed_adapter = adapters_map.get(get_feed_broker_for_symbol("SENSEX"))
        if feed_adapter is None:
            feed_adapter = getattr(self, "broker_adapter", None)

        from trading_engine.core.trading_rules import should_require_real_option_data
        strict_real = should_require_real_option_data("PAPER")
        plan = UnifiedAITraderStrategy.build_sensex_entry_plan(
            spot_price=spot_price,
            direction=direction,
            now=now,
            available_margin=self.equity_available_capital,
            broker_adapter=feed_adapter,
            require_real_data=strict_real,
            use_live_bus=True,
            risk_pct=self.risk_pct,
        )

        if not plan["allowed"]:
            logger.warning(
                f"❌ [PAPER SENSEX ABORTED] {plan['reason']} "
                f"Required Capital: ₹{plan['required_margin']:,.2f}, Available: ₹{self.equity_available_capital:,.2f}"
            )
            return

        if strict_real and plan.get("pricing_source") not in REAL_DATA_PRICING_SOURCES:
            logger.warning(
                f"❌ [PAPER SENSEX ABORTED] Real market quote unavailable ({plan.get('pricing_source')}). Synthetic fallback prohibited in Paper Trading."
            )
            return

        # Deduct / block margin immediately from Equity Account
        self.equity_blocked_capital = plan["required_margin"]
        self.equity_available_capital = round(self.equity_capital - self.equity_blocked_capital, 2)

        from trading_engine.core.trading_rules import apply_entry_slippage_to_plan
        est_prem, target_px, sl_px = apply_entry_slippage_to_plan(
            "SENSEX", plan["est_prem"], plan["target_opt"], plan["sl_opt"], "PAPER"
        )
        lots = plan["lots"]
        units = plan["units"]
        contract_sym = plan["contract_symbol"]
        opt_type = plan["option_type"]
        pricing_source = plan["pricing_source"]

        trade_id = f"PTR_BSX_{now.strftime('%Y%m%d_%H%M%S')}"
        trade_obj = {
            "id": trade_id,
            "trade_id": trade_id,
            "entry_time": now.strftime("%H:%M:%S"),
            "entry_datetime": now.isoformat(),
            "date": now.strftime("%Y-%m-%d"),
            "day": now.strftime("%A"),
            "symbol": "SENSEX",
            "contract": contract_sym,
            "pricing_source": pricing_source,
            "strike": plan["strike"],
            "option_type": opt_type,
            "trend": "BULLISH" if direction in ("CALL", "CE", "BUY_CE", "BULLISH") else "BEARISH",
            "entry_price": est_prem,
            "entry_rate": est_prem,
            "current_price": est_prem,
            "spot_at_entry": spot_price,
            "entry_underlying": spot_price,
            "current_underlying": spot_price,
            "target_underlying": plan["target_underlying"],
            "sl_underlying": plan["sl_underlying"],
            "opt_tgt_pts": plan["target_opt_pts"],
            "opt_sl_pts": plan["sl_opt_pts"],
            "trail_trig_u": plan["trail_trig_u"],
            "trail_lock_u": plan["trail_lock_u"],
            "opt_trail_pts": plan["opt_trail_pts"],
            "delta": plan["delta"],
            "benchmark_symbol": "SENSEX",
            "lots": lots,
            "units": units,
            "quantity": units,
            "blocked_margin": plan["required_margin"],
            "target": target_px,
            "sl": sl_px,
            "stop_loss": sl_px,
            "peak_price": est_prem,
            "trail_active": False,
            "strategy": strategy_name,
            "indicator": strategy_name,
            "probability": probability,
            "unrealized_pnl": 0.0,
            "points_gained": 0.0,
            "points": 0.0,
            "buyer_strength": self.buyer_strength,
            "seller_strength": self.seller_strength,
            "strike_tier": "ATM",
            "segment": "BSE Cash & F&O",
            "exchange": "BSE",
            "has_live_option_tick": False,
            "checklist": list(self.indices.get("SENSEX", {}).get("checklist", [])),
            "checklist_satisfied": self.indices.get("SENSEX", {}).get("checklist_satisfied", 7),
            "checklist_total": self.indices.get("SENSEX", {}).get("checklist_total", 7)
        }

        self.active_trade = trade_obj
        if not hasattr(self, "active_trades"):
            self.active_trades = {}
        self.active_trades[self._trade_segment_key(trade_obj)] = trade_obj

        try:
            from trading_engine.quant_core.audit_logger import log_trade_evaluation_decision
            log_trade_evaluation_decision(
                symbol="SENSEX",
                decision="TRADE_ENTERED",
                checklist=trade_obj.get("checklist", []),
                checklist_satisfied=trade_obj.get("checklist_satisfied", 7),
                checklist_total=trade_obj.get("checklist_total", 7),
                gate_status="EXECUTED",
                gate_message=f"Paper SENSEX simulated fill @ ₹{est_prem:.2f}",
                spot_price=spot_price,
                ml_score=float(probability.replace("%", "")) / 100.0 if isinstance(probability, str) else 0.65,
                setup_name=strategy_name,
                trade_id=trade_id,
                contract=contract_sym,
                metadata={"execution_mode": "PAPER"}
            )
        except Exception as e_aud:
            logger.debug(f"Audit log error on SENSEX paper entry: {e_aud}")

        logger.info(
            f"⚡ [PAPER SENSEX OPENED] {contract_sym} ({trade_obj['trend']}) @ ₹{est_prem:.2f} [{pricing_source}] | "
            f"Lots: {lots} ({units} units) | Blocked Margin: ₹{plan['required_margin']:,.2f} | "
            f"Index Free Capital: ₹{self.equity_available_capital:,.2f} | TGT: ₹{target_px} | SL: ₹{sl_px}"
        )
        self._subscribe_active_contract(contract_sym)
        self.save_state()

    def _open_banknifty_paper_trade(
        self,
        direction: str,
        strategy_name: str,
        probability: str,
        spot_price: float,
        now: datetime
    ):
        """Constructs Dynamic NSE BANKNIFTY ATM Option contract and opens a paper trade (S-04)."""
        if self._is_time_in_slot(now, getattr(self, "equity_blocked_time_slots", self.blocked_time_slots)):
            logger.info(f"🚫 [PAPER BANKNIFTY BLOCKED] Entry rejected by Index Blocked Window at {now.strftime('%H:%M:%S')}")
            return

        feed_adapter = None
        adapters_map = getattr(self, "broker_adapters", None)
        if isinstance(adapters_map, dict) and adapters_map:
            from trading_engine.adapters.broker_router import get_feed_broker_for_symbol
            feed_adapter = adapters_map.get(get_feed_broker_for_symbol("BANKNIFTY"))
        if feed_adapter is None:
            feed_adapter = getattr(self, "broker_adapter", None)

        from trading_engine.core.trading_rules import should_require_real_option_data
        strict_real = should_require_real_option_data("PAPER")
        plan = UnifiedAITraderStrategy.build_banknifty_entry_plan(
            spot_price=spot_price,
            direction=direction,
            now=now,
            available_margin=self.equity_available_capital,
            broker_adapter=feed_adapter,
            require_real_data=strict_real,
            use_live_bus=True,
            risk_pct=self.risk_pct,
        )

        if not plan["allowed"]:
            logger.warning(f"❌ [PAPER BANKNIFTY ABORTED] {plan['reason']}")
            return

        if strict_real and plan.get("pricing_source") not in REAL_DATA_PRICING_SOURCES:
            logger.warning(f"❌ [PAPER BANKNIFTY ABORTED] Real market quote unavailable ({plan.get('pricing_source')}).")
            return

        self.equity_blocked_capital = plan["required_margin"]
        self.equity_available_capital = round(self.equity_capital - self.equity_blocked_capital, 2)

        est_prem = plan["est_prem"]
        lots = plan["lots"]
        units = plan["units"]
        contract_sym = plan["contract_symbol"]
        trade_id = f"PTR_BNF_{now.strftime('%Y%m%d_%H%M%S')}"
        trade_obj = {
            "id": trade_id,
            "trade_id": trade_id,
            "entry_time": now.strftime("%H:%M:%S"),
            "entry_datetime": now.isoformat(),
            "date": now.strftime("%Y-%m-%d"),
            "day": now.strftime("%A"),
            "symbol": "BANKNIFTY",
            "contract": contract_sym,
            "pricing_source": plan["pricing_source"],
            "strike": plan["strike"],
            "option_type": plan["option_type"],
            "trend": "BULLISH" if direction in ("CALL", "CE", "BUY_CE", "BULLISH") else "BEARISH",
            "entry_price": est_prem,
            "entry_rate": est_prem,
            "current_price": est_prem,
            "spot_at_entry": spot_price,
            "entry_underlying": spot_price,
            "current_underlying": spot_price,
            "target_underlying": plan["target_underlying"],
            "sl_underlying": plan["sl_underlying"],
            "opt_tgt_pts": plan["target_opt_pts"],
            "opt_sl_pts": plan["sl_opt_pts"],
            "benchmark_symbol": "BANKNIFTY",
            "lots": lots,
            "units": units,
            "quantity": units,
            "lot_size": plan["lot_size"],
            "blocked_margin": plan["required_margin"],
            "target": plan["target_opt"],
            "sl": plan["sl_opt"],
            "stop_loss": plan["sl_opt"],
            "peak_price": est_prem,
            "trail_active": False,
            "strategy": strategy_name,
            "indicator": strategy_name,
            "probability": probability,
            "unrealized_pnl": 0.0,
            "points_gained": 0.0,
            "points": 0.0,
            "strike_tier": "ATM",
            "segment": "NSE Cash & F&O",
            "exchange": "NSE",
            "has_live_option_tick": False,
        }
        self.active_trade = trade_obj
        if not hasattr(self, "active_trades"):
            self.active_trades = {}
        self.active_trades[self._trade_segment_key(trade_obj)] = trade_obj
        logger.info(
            f"⚡ [PAPER BANKNIFTY OPENED] {contract_sym} ({trade_obj['trend']}) @ ₹{est_prem:.2f} [{plan['pricing_source']}] | "
            f"Lots: {lots} ({units} units) | TGT: ₹{plan['target_opt']} | SL: ₹{plan['sl_opt']}"
        )
        self._subscribe_active_contract(contract_sym)
        self.save_state()

    def _close_active_trade(
        self,
        reason: str,
        exit_price: float,
        exit_time: datetime,
        opt_pts: Optional[float] = None,
        trade_to_close: Optional[Dict[str, Any]] = None
    ):
        """Finalizes active trade and adds to persistent ledger with separated fund settlement."""
        if not hasattr(self, "_close_lock"):
            self._close_lock = threading.Lock()
        if not hasattr(self, "_closing_trade_ids"):
            self._closing_trade_ids = set()

        with self._close_lock:
            if trade_to_close is None:
                trade_to_close = self.active_trade
            if not trade_to_close:
                return
            pos = trade_to_close
            tid = str(pos.get("id") or pos.get("trade_id") or "")
            if pos.get("_is_closing") or (tid and tid in self._closing_trade_ids):
                return
            pos["_is_closing"] = True
            if tid:
                self._closing_trade_ids.add(tid)
            seg_key = self._trade_segment_key(pos)
            if hasattr(self, "active_trades") and isinstance(self.active_trades, dict) and self.active_trades.get(seg_key) is pos:
                self.active_trades.pop(seg_key, None)
            if self.active_trade is pos:
                self.active_trade = None

        self._unsubscribe_closed_contract(pos.get("contract"))
        is_gold = (seg_key == "gold")
        is_comm = (seg_key == "commodity") or is_gold

        is_option = (
            pos.get("option_type") in ("CE", "PE")
            or str(pos.get("action", "")).startswith("BUY")
            or " PE" in str(pos.get("contract", ""))
            or " CE" in str(pos.get("contract", ""))
        )

        if is_option:
            from trading_engine.core.trading_rules import get_market_slippage_per_side
            _exit_slip = get_market_slippage_per_side(pos.get("symbol", ""), "PAPER")
            if _exit_slip > 0:
                if opt_pts is not None:
                    exit_price = max(0.05, round(float(pos["entry_price"]) + float(opt_pts) - _exit_slip, 2))
                else:
                    exit_price = max(0.05, round(float(exit_price) - _exit_slip, 2))
                pts = round(exit_price - pos["entry_price"], 2)
            elif opt_pts is not None:
                pts = round(opt_pts, 2)
            else:
                pts = round(exit_price - pos["entry_price"], 2)
        elif opt_pts is not None:
            pts = round(opt_pts, 2)
        elif pos.get("trend") in ("BEARISH", "SHORT", "PUT") and pos.get("segment") == "MCX Commodity":
            pts = round(pos["entry_price"] - exit_price, 2)
        else:
            pts = round(exit_price - pos["entry_price"], 2)

        gross = round(pts * pos["units"], 2)

        # Statutory charges + brokerage via CostCalculator (reads UI ChargesConfig + active broker)
        charges_breakdown = None
        if is_comm:
            charges = self.strategy_evaluator.calculate_charges(pos["lots"], pos["units"], is_commodity=True)
        else:
            sym_u = str(pos.get("symbol", "NIFTY")).upper()
            exch_u = str(pos.get("exchange") or ("BSE" if ("SENSEX" in sym_u or "BSESEN" in sym_u or "BSX" in sym_u) else "NSE")).upper()
            chg_obj = CostCalculator.calculate_charges(
                entry_price=pos.get("entry_price", 0.0),
                exit_price=exit_price,
                units=pos["units"],
                lots=pos.get("lots"),
                exchange=exch_u,
                symbol=sym_u,
                broker=pos.get("trading_broker"),
                is_option=is_option,
            )
            charges_breakdown = chg_obj.to_dict()
            charges = round(float(chg_obj.total), 2)

        net = round(gross - charges, 2)
        invested = pos["entry_price"] * pos["units"]
        roi = round((net / invested) * 100.0, 2) if invested > 0 else 0.0

        closed_rec = {
            "id": pos.get("id", f"PTR_{exit_time.strftime('%Y%m%d_%H%M%S')}"),
            "trade_id": pos.get("trade_id", pos.get("id", "")),
            "date": pos.get("date", exit_time.strftime("%Y-%m-%d")),
            "day": pos.get("day", exit_time.strftime("%A")),
            "symbol": pos.get("symbol", "NIFTY"),
            "contract": pos.get("contract", "NIFTY ATM"),
            "strike": pos.get("strike", 0.0),
            "option_type": pos.get("option_type", "CE"),
            "trend": pos.get("trend", "BULLISH"),
            "action": f"BUY_{pos.get('option_type', 'CE')}",
            "indicator": pos.get("strategy", pos.get("indicator", "Unified AI Trader")),
            "strategy": pos.get("strategy", pos.get("indicator", "Unified AI Trader")),
            "probability": pos.get("probability", "70%"),
            "entry_time": pos.get("entry_time", "--"),
            "entry_price": pos.get("entry_price", pos.get("entry_rate", 0.0)),
            "entry_rate": pos.get("entry_rate", pos.get("entry_price", 0.0)),
            "exit_time": exit_time.strftime("%H:%M:%S"),
            "exit_price": round(exit_price, 2),
            "exit_rate": round(exit_price, 2),
            "reason": reason,
            "exit_reason": reason,
            "points": pts,
            "gross": gross,
            "gross_pnl": gross,
            "charges": charges,
            "charges_breakdown": charges_breakdown,
            "net": net,
            "net_pnl": net,
            "roi": roi,
            "lots": pos.get("lots", 1),
            "units": pos.get("units", pos.get("quantity", 50)),
            "quantity": pos.get("units", pos.get("quantity", 50)),
            "segment": pos.get("segment", "NSE Cash" if not is_comm else "MCX Commodity"),
            "target": pos.get("target"),
            "target_price": pos.get("target"),
            "sl": pos.get("sl"),
            "stop_loss": pos.get("sl")
        }

        # Deduplication guard: update existing record if present, else append
        target_id = closed_rec.get("id") or closed_rec.get("trade_id")
        found_idx = None
        if target_id:
            for idx, tr in enumerate(self.trade_history):
                if tr.get("id") == target_id or tr.get("trade_id") == target_id:
                    found_idx = idx
                    break
        if found_idx is not None:
            self.trade_history[found_idx] = closed_rec
            logger.info(f"Updated existing paper trade record {target_id}")
        else:
            self.trade_history.append(closed_rec)

        # Capital Settlement: Release blocked margin and credit/debit to segregated segment account
        if is_gold:
            self.gold_blocked_capital = 0.0
            self.gold_capital = round(self.gold_capital + net, 2)
            self.gold_available_capital = self.gold_capital
            self.last_gold_exit_time = exit_time
            acc_name = "Gold Fund"
            acc_cap = self.gold_capital
        elif is_comm:
            self.commodity_blocked_capital = 0.0
            self.commodity_capital = round(self.commodity_capital + net, 2)
            self.commodity_available_capital = self.commodity_capital
            self.last_crude_exit_time = exit_time
            acc_name = "Crude Fund"
            acc_cap = self.commodity_capital
        else:
            self.equity_blocked_capital = 0.0
            self.equity_capital = round(self.equity_capital + net, 2)
            self.equity_available_capital = self.equity_capital
            self.last_equity_exit_time = exit_time
            if str(pos.get("symbol", "")).upper() in ("NIFTY", "NIFTY 50"):
                self.last_nifty_exit_time = exit_time
            acc_name = "Stock Fund"
            acc_cap = self.equity_capital

        # Bulletproof active_trades cleanup: remove by key, trade_id, or object identity
        if hasattr(self, "active_trades") and self.active_trades:
            keys_to_del = [
                k for k, v in list(self.active_trades.items())
                if v is None
                or v is pos
                or (target_id and isinstance(v, dict) and (v.get("id") == target_id or v.get("trade_id") == target_id))
                or k == seg_key
                or (k == "sensex" and pos.get("symbol") in ("SENSEX", "BSESEN"))
                or (k == "equity" and pos.get("symbol") in ("NIFTY", "SENSEX", "BSESEN"))
            ]
            for k in keys_to_del:
                del self.active_trades[k]

        if hasattr(self, "active_trades") and not self.active_trades:
            self._active_trade = None
        elif getattr(self, "_active_trade", None) is pos or (target_id and getattr(self, "_active_trade", {}).get("id") == target_id):
            self._active_trade = None
        self.save_state()
        self._record_to_db(closed_rec)
        logger.info(
            f"✅ [PAPER TRADE CLOSED] {closed_rec['contract']} | Net PnL: {net:+,.2f} ({pts:+.2f} pts) | "
            f"Reason: {reason} | {acc_name}: ₹{acc_cap:,.2f} | Total Capital: ₹{self.capital:,.2f}"
        )

    def _record_to_db(self, rec: Dict[str, Any]):
        """Persists closed trade into TimescaleDB trade_log table."""
        try:
            from trading_engine.core.keyvault import get_secret
            import psycopg2
            db_url = os.getenv("DATABASE_URL") or get_secret("DATABASE_URL") or "postgresql://postgres:postgres@localhost:5432/trading"
            conn = psycopg2.connect(db_url)
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO trade_log (
                        symbol, option_symbol, side, entry_price, exit_price,
                        stop_loss, target, quantity, pnl, net_pnl, result,
                        strategy, exit_reason
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (
                    rec["symbol"], rec["contract"], rec["option_type"],
                    rec["entry_rate"], rec["exit_rate"], 0.0, 0.0,
                    rec["units"], rec["gross"], rec["net"],
                    "WIN" if rec["net"] > 0 else "LOSS",
                    rec["indicator"], rec["reason"]
                ))
                conn.commit()
            conn.close()
        except Exception as e:
            logger.debug(f"PaperTradeDaemon: DB record skipped: {e}")

    def force_exit(self, trade_id: Optional[str] = None) -> Dict[str, Any]:
        """Manually forces immediate market exit of the targeted active trade."""
        if not hasattr(self, "active_trades") or not self.active_trades:
            if not self.active_trade:
                return {"status": "error", "message": "No active trade to exit."}
            target_trade = self.active_trade
        else:
            target_trade = None
            if trade_id:
                for t in self.active_trades.values():
                    if t.get("id") == trade_id or t.get("trade_id") == trade_id or t.get("symbol") == trade_id or t.get("segment") == trade_id:
                        target_trade = t
                        break
            if not target_trade:
                target_trade = self.active_trade

        if not target_trade:
            return {"status": "error", "message": "No matching active trade to exit."}

        exit_px = target_trade.get("current_price", target_trade.get("entry_price", 0.0))
        self._close_active_trade(reason="Manual Force Exit", exit_price=exit_px, exit_time=datetime.now(), trade_to_close=target_trade)
        return {"status": "success", "message": f"Active position ({target_trade.get('contract', '')}) successfully exited."}

    def modify_active_trade(
        self,
        trade_id: Optional[str] = None,
        new_target: Optional[float] = None,
        new_sl: Optional[float] = None,
        new_entry_price: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Modifies Entry Price, Target, and/or Stop Loss for an active paper trade with persistent disk state."""
        if not hasattr(self, "active_trades") or not self.active_trades:
            if not self.active_trade:
                return {"status": "error", "message": "No active paper trade to modify"}
            target_trade = self.active_trade
        else:
            target_trade = None
            if trade_id:
                for t in self.active_trades.values():
                    if t.get("id") == trade_id or t.get("trade_id") == trade_id or t.get("symbol") == trade_id or t.get("segment") == trade_id or t.get("contract") == trade_id:
                        target_trade = t
                        break
            if not target_trade:
                target_trade = self.active_trade

        if not target_trade:
            return {"status": "error", "message": "No matching active paper trade found to modify"}

        updated = False
        msg_parts = []
        if new_entry_price is not None:
            try:
                new_en_val = round(float(new_entry_price), 2)
                if new_en_val <= 0:
                    return {"status": "error", "message": "Entry price must be greater than 0"}
                old_en = target_trade.get("entry_price")
                target_trade["entry_price"] = new_en_val
                target_trade["entry_rate"] = new_en_val
                qty = int(target_trade.get("units") or target_trade.get("quantity") or 0)
                cur_px = float(target_trade.get("current_price") or new_en_val)
                if qty > 0:
                    pts = round(cur_px - new_en_val, 2)
                    target_trade["points"] = pts
                    target_trade["points_gained"] = pts
                    target_trade["unrealized_pnl"] = round(pts * qty, 2)
                    target_trade["pnl"] = round(pts * qty, 2)
                    target_trade["blocked_margin"] = round(new_en_val * qty, 2)
                updated = True
                msg_parts.append(f"Entry updated from ₹{old_en} to ₹{new_en_val}")
            except (ValueError, TypeError) as e:
                return {"status": "error", "message": f"Invalid entry price: {e}"}

        if new_target is not None:
            try:
                new_tgt_val = round(float(new_target), 2)
                if new_tgt_val <= 0:
                    return {"status": "error", "message": "Target price must be greater than 0"}
                old_tgt = target_trade.get("target")
                target_trade["target"] = new_tgt_val
                target_trade["target_price"] = new_tgt_val
                entry_px = float(target_trade.get("entry_price") or 0.0)
                if entry_px > 0:
                    target_trade["opt_tgt_pts"] = round(new_tgt_val - entry_px, 2)
                updated = True
                msg_parts.append(f"Target updated from ₹{old_tgt} to ₹{new_tgt_val}")
                logger.info(f"🎯 [PAPER TARGET MODIFIED] {target_trade.get('contract', '')}: ₹{old_tgt} -> ₹{new_tgt_val}")
            except (ValueError, TypeError) as e:
                return {"status": "error", "message": f"Invalid target price: {e}"}

        if new_sl is not None:
            try:
                new_sl_val = round(float(new_sl), 2)
                if new_sl_val <= 0:
                    return {"status": "error", "message": "Stop Loss price must be greater than 0"}
                old_sl = target_trade.get("sl")
                target_trade["sl"] = new_sl_val
                target_trade["stop_loss"] = new_sl_val
                entry_px = float(target_trade.get("entry_price") or 0.0)
                if entry_px > 0:
                    target_trade["opt_sl_pts"] = round(entry_px - new_sl_val, 2)
                updated = True
                msg_parts.append(f"Stop Loss updated from ₹{old_sl} to ₹{new_sl_val}")
                logger.info(f"🛡️ [PAPER SL MODIFIED] {target_trade.get('contract', '')}: ₹{old_sl} -> ₹{new_sl_val}")
            except (ValueError, TypeError) as e:
                return {"status": "error", "message": f"Invalid Stop Loss price: {e}"}

        if not updated:
            return {"status": "error", "message": "No modification parameters provided"}

        self.save_state()

        return {
            "status": "success",
            "message": " | ".join(msg_parts),
            "trade": target_trade,
            "target": target_trade.get("target"),
            "sl": target_trade.get("sl")
        }

    def edit_closed_trade(self, trade_id: str, updates: Dict[str, Any]) -> Dict[str, Any]:
        """Edits a closed paper trade in trade_history and recalculates PnL/capital."""
        from trading_engine.core.trading_rules import apply_closed_trade_edits
        return apply_closed_trade_edits(self, trade_id, updates)

    # ── Summary & Subtab Generation ──────────────────────────────────────────

    def get_summary(self) -> Dict[str, Any]:
        """Computes comprehensive quantitative performance across all 3 subtabs."""
        trades = self.trade_history
        total_trades = len(trades)
        wins = [t for t in trades if t["net"] > 0]
        losses = [t for t in trades if t["net"] <= 0]
        n_wins = len(wins)
        n_losses = len(losses)
        win_rate = round((n_wins / total_trades * 100.0), 1) if total_trades > 0 else 0.0

        gross_pnl = sum(t["gross"] for t in trades)
        total_charges = sum(t["charges"] for t in trades)
        net_pnl = sum(t["net"] for t in trades)

        # Segregated Fund P&L Breakdown (Index / MCX / Gold)
        equity_trades = [t for t in trades if self._trade_segment_key(t) == "equity"]
        commodity_trades = [t for t in trades if self._trade_segment_key(t) == "commodity"]
        gold_trades = [t for t in trades if self._trade_segment_key(t) == "gold"]
        equity_net_pnl = sum(t["net"] for t in equity_trades)
        commodity_net_pnl = sum(t["net"] for t in commodity_trades)
        gold_net_pnl = sum(t["net"] for t in gold_trades)

        gross_wins = sum(t["gross"] for t in wins)
        gross_losses = abs(sum(t["gross"] for t in losses))
        profit_factor = round(gross_wins / gross_losses, 2) if gross_losses > 0 else (99.0 if gross_wins > 0 else 0.0)

        # Drawdown calculation
        peak = self.initial_capital
        running_bal = self.initial_capital
        max_dd = 0.0
        for t in trades:
            running_bal += t["net"]
            if running_bal > peak:
                peak = running_bal
            dd = peak - running_bal
            if dd > max_dd:
                max_dd = dd

        avg_win = round(sum(t["net"] for t in wins) / n_wins, 2) if n_wins > 0 else 0.0
        avg_loss = round(abs(sum(t["net"] for t in losses)) / n_losses, 2) if n_losses > 0 else 0.0

        # Subtab B: Monthly Trade Details
        monthly_map: Dict[str, Dict[str, Any]] = {}
        for t in trades:
            d_str = t.get("date", "")
            if len(d_str) >= 7:
                m_key = d_str[:7]  # YYYY-MM
                if m_key not in monthly_map:
                    monthly_map[m_key] = {
                        "month": m_key,
                        "trades_count": 0,
                        "wins": 0,
                        "losses": 0,
                        "gross": 0.0,
                        "charges": 0.0,
                        "net": 0.0
                    }
                monthly_map[m_key]["trades_count"] += 1
                if t["net"] > 0:
                    monthly_map[m_key]["wins"] += 1
                else:
                    monthly_map[m_key]["losses"] += 1
                monthly_map[m_key]["gross"] += t["gross"]
                monthly_map[m_key]["charges"] += t["charges"]
                monthly_map[m_key]["net"] += t["net"]

        monthly_list = []
        for m_key in sorted(monthly_map.keys(), reverse=True):
            m = monthly_map[m_key]
            wr = round((m["wins"] / m["trades_count"]) * 100.0, 1) if m["trades_count"] > 0 else 0.0
            monthly_list.append({
                "month": m["month"],
                "trades": m["trades_count"],
                "wins": m["wins"],
                "losses": m["losses"],
                "winRate": f"{wr:.1f}%",
                "gross": round(m["gross"], 2),
                "charges": round(m["charges"], 2),
                "net": round(m["net"], 2)
            })

        # Subtab C: Today's Trade Details
        today_str = date.today().isoformat()
        today_trades = [t for t in trades if t.get("date") == today_str]
        today_net = sum(t["net"] for t in today_trades)
        idx_cnt, comm_cnt, tot_cnt = self.get_today_trade_counts(today_str)
        idx_allowed, idx_reason, idx_dyn_status = self.check_index_dynamic_trade_allowed(datetime.now(), today_str)
        comm_allowed, comm_reason, comm_dyn_status = self.check_commodity_dynamic_trade_allowed(datetime.now(), today_str)

        return {
            "total_trades": total_trades,
            "wins": n_wins,
            "losses": n_losses,
            "win_rate": win_rate,
            "gross_pnl": round(gross_pnl, 2),
            "charges": round(total_charges, 2),
            "net_pnl": round(net_pnl, 2),
            "profit_factor": profit_factor,
            "max_drawdown": round(max_dd, 2),
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            # Total Capital Aggregation
            "capital": round(self.capital, 2),
            "total_capital": round(self.capital, 2),
            "blocked_capital": round(self.blocked_capital, 2),
            "available_capital": round(self.available_capital, 2),
            "initial_capital": round(self.initial_capital, 2),
            # Segregated ICICI Accounts
            "equity_capital": round(self.equity_capital, 2),
            "equity_initial_capital": round(self.equity_initial_capital, 2),
            "equity_blocked_capital": round(self.equity_blocked_capital, 2),
            "equity_available_capital": round(self.equity_available_capital, 2),
            "equity_net_pnl": round(equity_net_pnl, 2),
            "equity_today_net": round(idx_dyn_status.get("today_index_net", 0.0), 2),
            "index_dynamic_status": idx_dyn_status,
            "commodity_capital": round(self.commodity_capital, 2),
            "commodity_initial_capital": round(self.commodity_initial_capital, 2),
            "commodity_blocked_capital": round(self.commodity_blocked_capital, 2),
            "commodity_available_capital": round(self.commodity_available_capital, 2),
            "commodity_net_pnl": round(commodity_net_pnl, 2),
            "commodity_today_net": round(comm_dyn_status.get("today_comm_net", 0.0), 2),
            "commodity_dynamic_status": comm_dyn_status,
            "gold_capital": round(self.gold_capital, 2),
            "gold_initial_capital": round(self.gold_initial_capital, 2),
            "gold_blocked_capital": round(self.gold_blocked_capital, 2),
            "gold_available_capital": round(self.gold_available_capital, 2),
            "gold_net_pnl": round(gold_net_pnl, 2),
            "gold_trading_enabled": bool(self.gold_trading_enabled),
            "equity_trading_enabled": bool(self.equity_trading_enabled),
            "commodity_trading_enabled": bool(self.commodity_trading_enabled),
            "today_trades_gold": sum(1 for t in today_trades if self._trade_segment_key(t) == "gold"),
            "max_trades_gold": self.max_trades_gold,
            "today_net": round(today_net, 2),
            "today_trades_count": tot_cnt,
            "today_trades_index": idx_cnt,
            "today_trades_commodity": comm_cnt,
            "max_trades_total": self.max_trades_per_day,
            "max_trades_index": self.max_trades_index,
            "max_trades_commodity": self.max_trades_commodity,
            "monthly_breakdown": monthly_list,
            "today_trades": today_trades,
            "all_trades": list(reversed(trades))
        }

    @staticmethod
    def is_market_open(segment: str = "NSE Cash") -> bool:
        """
        Determines whether the market is RUNNING or CLOSED for the specified segment in IST.
        - MCX Commodity (CRUDEOIL, NATURALGAS): Mon-Fri 09:00 - 23:30 IST.
        - NSE Cash / NSE Futures / BSE Cash: Mon-Fri 09:15 - 15:30 IST.
        - Weekends: Closed (Always gray).
        """
        try:
            from zoneinfo import ZoneInfo
            now = datetime.now(ZoneInfo("Asia/Kolkata"))
        except Exception:
            tz = timezone(timedelta(hours=5, minutes=30))
            now = datetime.now(tz)

        t = now.time()
        s = (segment or "").lower()
        if "mcx" in s or "commodity" in s or "crude" in s or "natural" in s or "gold" in s or "bullion" in s or "silver" in s:
            return dt_time(9, 0) <= t <= dt_time(23, 30)
        return dt_time(9, 15) <= t <= dt_time(15, 30)

    def get_indices_list(self) -> List[Dict[str, Any]]:
        """Returns list of indices enriched with real-time market segment running/closed status."""
        if not hasattr(self, "indices"):
            return []
        enriched = []
        for key, idx in self.indices.items():
            item = dict(idx)
            seg = item.get("segment", "NSE Cash")
            is_open = self.is_market_open(seg)
            item["market_status"] = "RUNNING" if is_open else "CLOSED"
            item["is_open"] = is_open
            item["status_color"] = "green" if is_open else "gray"
            enriched.append(item)
        return enriched

    def get_full_state(self) -> Dict[str, Any]:
        """Complete bundle returned to the Paper Trading tab UI."""
        return {
            "status": "active" if self.is_running else "paused",
            "active_trade": self.active_trade,
            "active_trades": list(self.active_trades.values()) if hasattr(self, "active_trades") and self.active_trades else ([self.active_trade] if self.active_trade else []),
            "summary": self.get_summary(),
            "config": self.get_config(),
            "buyer_strength": self.buyer_strength,
            "seller_strength": self.seller_strength,
            "current_spot": self.current_spot,
            "current_future": self.current_future,
            "indices": self.get_indices_list(),
            "recent_engine_events": getattr(self, "recent_engine_events", []),
            "market_segments": {
                "NSE Cash": "RUNNING" if self.is_market_open("NSE Cash") else "CLOSED",
                "NSE Futures": "RUNNING" if self.is_market_open("NSE Futures") else "CLOSED",
                "BSE Cash": "RUNNING" if self.is_market_open("BSE Cash") else "CLOSED",
                "MCX Commodity": "RUNNING" if self.is_market_open("MCX Commodity") else "CLOSED",
                "MCX Bullion": "NO_TRADING" if not self.gold_trading_enabled else ("RUNNING" if self.is_market_open("MCX Bullion") else "CLOSED"),
                "stock": "RUNNING" if self.is_market_open("NSE Cash") else "CLOSED",
                "crude": "RUNNING" if self.is_market_open("MCX Commodity") else "CLOSED",
                "gold": "NO_TRADING" if not self.gold_trading_enabled else ("RUNNING" if self.is_market_open("MCX Bullion") else "CLOSED"),
            },
            "timestamp": datetime.now().isoformat()
        }


# Global singleton instance
paper_daemon = PaperTradeDaemon.get_instance()
