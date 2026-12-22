"""
Autonomous Live Trading Engine Daemon with Safety Arming Switch
==============================================================
Operates in the background receiving live WebSocket ticks.
Features:
1. Master Safety Toggle: Disarmed (Standby) vs Armed (Active Execution)
2. Dry-Run / Simulated Broker Execution: Order API is stubbed/mocked (ready for live broker dispatch)
3. Institutional Margin / Capital Blocking Accounting:
   - Total Capital
   - Blocked Capital (Margin Utilized)
   - Available / Free Capital
4. Dynamic ATM CE/PE Option selection via OptionResolver
5. Sub-second tick-level Stop-Loss & Target evaluation
6. TimescaleDB persistence and real-time WebSocket state broadcasting
"""

import os
import sys
import json
import logging
import threading
from datetime import datetime, date, timedelta, time as dt_time, timezone
from pathlib import Path
from typing import Dict, Any, Optional, List, Tuple
import numpy as np
import pandas as pd

from trading_engine.quant_core.option_resolver import OptionResolver
from trading_engine.quant_core.strategies.unified_ai_trader import UnifiedAITraderStrategy, UnifiedSignal, REAL_DATA_PRICING_SOURCES

logger = logging.getLogger("LiveTradeDaemon")
logger.setLevel(logging.INFO)
if not logger.handlers:
    _sh = logging.StreamHandler(sys.stdout)
    _sh.setLevel(logging.INFO)
    _sh.setFormatter(logging.Formatter("[%(levelname)s] LiveDaemon: %(message)s"))
    logger.addHandler(_sh)

DATA_DIR = Path(__file__).resolve().parent.parent.parent / "data"
STATE_FILE = DATA_DIR / "live_state.json"


class LiveTradeDaemon:
    """
    Autonomous Live Trading Daemon with Hardware Safety Arming Switch.
    """

    _instance = None

    @classmethod
    def get_instance(cls):
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __init__(self):
        DATA_DIR.mkdir(parents=True, exist_ok=True)

        # Safety & Execution Control
        self.execution_mode: str = "LIVE"  # Genuine live broker order dispatch (ICICI Direct Breeze / Kite)

        # 3-Mode Segment Operation (Options: "Disabled", "Manual", "Automatic")
        # Mandate: Default is "Disabled" individually on all 3 segments
        self.index_live_mode: str = "Disabled"
        self.commodity_live_mode: str = "Disabled"
        self.gold_live_mode: str = "Disabled"

        # AI Recommendations Store (for Manual Mode)
        self.recommendations: Dict[str, Optional[Dict[str, Any]]] = {
            "index": None,
            "commodity": None,
            "gold": None
        }

        # Real Broker Account State (ICICI Direct Breeze API)
        self.broker_name: str = "ICICI Direct Breeze"
        self.bank_account: str = "624401093398"
        self.broker_connected: bool = True
        self.allocated_fno: float = 2953.88
        self.blocked_fno: float = 0.0
        self.available_fno: float = 2953.88

        # Real MCX Commodity Funds from ICICI Direct
        self.allocated_commodity: float = 5000.00
        self.blocked_commodity: float = 0.0
        self.available_commodity: float = 5000.00

        self.unallocated_balance: float = 12442.17
        self.total_liquid_funds: float = 20396.05
        self.last_broker_sync: Optional[str] = None
        self._last_sync_timestamp: float = 0.0

        # Strict Daily API Quota Tracking (Max 5,000 Breeze REST calls/day)
        self.api_calls_count: int = 4
        self.api_calls_date: str = datetime.now().strftime("%Y-%m-%d")
        self.api_quota_limit: int = 5000

        # Multi-Broker Adapters initialization (Kite & Breeze)
        try:
            from trading_engine.adapters.breeze_adapter import default_breeze_adapter
            from trading_engine.adapters.kite_adapter import default_kite_adapter
            self.broker_adapters = {
                "breeze": default_breeze_adapter,
                "kite": default_kite_adapter,
            }
            self.broker_adapter = default_breeze_adapter
        except Exception as e_adapt:
            logger.warning(f"Error initializing broker adapters on LiveTradeDaemon: {e_adapt}")
            self.broker_adapters = {}
            self.broker_adapter = None

        # Configuration (synchronized with Config Cogwheel modal)
        self.strategy = "dual_xgboost_macro"
        self.strategy_evaluator = UnifiedAITraderStrategy.get_instance()

        # Triple-Fund Segregated Capital Architecture (Separate Index, MCX & Gold Accounts)
        # Default equity capital is synchronized with real Breeze F&O available funds (₹2,953.88)
        self.equity_initial_capital: float = self.allocated_fno if self.allocated_fno > 0 else 2953.88
        self.equity_capital: float = self.allocated_fno if self.allocated_fno > 0 else 2953.88
        self.equity_blocked_capital: float = self.blocked_fno
        self.equity_available_capital: float = self.available_fno if self.available_fno > 0 else 2953.88

        # Default commodity capital is synchronized with real Breeze MCX available funds (₹5,000.00)
        self.commodity_initial_capital: float = self.allocated_commodity if self.allocated_commodity > 0 else 5000.0
        self.commodity_capital: float = self.allocated_commodity if self.allocated_commodity > 0 else 5000.0
        self.commodity_blocked_capital: float = self.blocked_commodity
        self.commodity_available_capital: float = self.available_commodity if self.available_commodity > 0 else 5000.0

        self.gold_initial_capital: float = 50000.0
        self.gold_capital: float = 50000.0
        self.gold_blocked_capital: float = 0.0
        self.gold_available_capital: float = 50000.0

        self.symbol = "NIFTY"
        self.max_trades_per_day = 0  # 0 = Infinite / unlimited trades per day
        self.max_trades_index = 0    # 0 = Infinite / unlimited trades per day
        self.max_trades_commodity = 0  # 0 = Infinite / unlimited trades per day
        self.max_trades_gold = 0     # 0 = Infinite / unlimited trades per day

        # Per-Segment Trading Toggles & Independent Configurations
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
        self._active_trade: Optional[Dict[str, Any]] = None
        self.active_trades: Dict[str, Dict[str, Any]] = {}
        self.trade_history: List[Dict[str, Any]] = []
        self.last_crude_exit_time: Optional[datetime] = None
        self.last_equity_exit_time: Optional[datetime] = None
        self.last_gold_exit_time: Optional[datetime] = None

        # Real-time market metrics
        self.current_spot: float = 24536.60
        self.current_future: float = 24560.00
        self.prev_tick_price: float = 24536.60
        self.forming_bars: Dict[str, Dict[str, Any]] = {}
        self.bar_history: Dict[str, List[Dict[str, Any]]] = {}
        self._bar_lock = threading.Lock()

        # Real-time Indices Statistics (NIFTY 50, NIFTY-I, BANKNIFTY, SENSEX)
        self.indices: Dict[str, Dict[str, Any]] = {
            "NIFTY": {
                "name": "NIFTY 50",
                "symbol": "NIFTY",
                "segment": "NSE Cash",
                "badge": "SPOT",
                "ltp": 24536.60,
                "atm_strike": 24550,
                "strike_step": 50,
                "change_pts": 576.00,
                "change_pct": 2.40,
                "trend": "UP",
                "high": 24579.90,
                "low": 24296.30,
                "open": 24378.05,
                "prev_close": 23960.60,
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
                "ltp": 24560.00,
                "atm_strike": 24550,
                "strike_step": 50,
                "change_pts": 589.30,
                "change_pct": 2.46,
                "trend": "UP",
                "high": 24605.00,
                "low": 24311.00,
                "open": 24320.00,
                "prev_close": 23970.70,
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
                "ltp": 57773.65,
                "atm_strike": 57800,
                "strike_step": 100,
                "change_pts": 1860.05,
                "change_pct": 3.33,
                "trend": "UP",
                "high": 57847.65,
                "low": 56718.20,
                "open": 57102.80,
                "prev_close": 55913.60,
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
                "ltp": 79310.01,
                "atm_strike": 79300,
                "strike_step": 100,
                "change_pts": 2008.61,
                "change_pct": 2.60,
                "trend": "UP",
                "high": 79470.03,
                "low": 78520.56,
                "open": 78910.94,
                "prev_close": 77301.40,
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
                "ltp": 8551.00,
                "atm_strike": 8550,
                "strike_step": 50,
                "change_pts": 187.00,
                "change_pct": 2.24,
                "trend": "UP",
                "high": 8594.00,
                "low": 8191.00,
                "open": 8219.00,
                "prev_close": 8364.00,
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
                "ltp": 282.40,
                "atm_strike": 280,
                "strike_step": 5,
                "change_pts": 2.35,
                "change_pct": 0.84,
                "trend": "UP",
                "high": 289.10,
                "low": 277.50,
                "open": 280.05,
                "prev_close": 280.05,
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
                "ltp": 135900.0,
                "atm_strike": 135900,
                "strike_step": 100,
                "change_pts": 0.0,
                "change_pct": 0.0,
                "trend": "UP",
                "high": 136000.0,
                "low": 135800.0,
                "open": 135900.0,
                "prev_close": 135900.0,
                "ml_score": 0.50,
                "ml_pct": "50%",
                "ml_direction": "SCANNING",
                "ml_setup": "Bullion Macro Scanning",
                "ml_threshold": "60%",
                "is_armed_signal": False,
                "updated_at": datetime.now().isoformat()
            }
        }

        # Buyer vs Seller Strength Meter
        self.buyer_strength: float = 50.0
        self.seller_strength: float = 50.0

        # Restore state from disk & bootstrap today's candle history
        self.load_state()
        self.bootstrap_bars_from_db()

    @property
    def active_trade(self) -> Optional[Dict[str, Any]]:
        """Returns the primary active trade or equity/commodity trade."""
        if not hasattr(self, "active_trades") or not self.active_trades:
            return getattr(self, "_active_trade", None)
        if "equity" in self.active_trades:
            return self.active_trades["equity"]
        if "commodity" in self.active_trades:
            return self.active_trades["commodity"]
        return list(self.active_trades.values())[0]

    @active_trade.setter
    def active_trade(self, val: Optional[Dict[str, Any]]):
        if not hasattr(self, "active_trades"):
            self.active_trades = {}
        self._active_trade = val
        if val is None:
            self.active_trades.clear()
        else:
            self.active_trades[self._trade_segment_key(val)] = val

    @staticmethod
    def _is_gold_trade(trade: Optional[Dict[str, Any]]) -> bool:
        if not trade:
            return False
        sym = str(trade.get("symbol", "")).upper()
        seg = str(trade.get("segment", "")).upper()
        con = str(trade.get("contract", "")).upper()
        return any(k in sym or k in con for k in ("GOLD", "SILVER")) or "BULLION" in seg

    @classmethod
    def _is_commodity_trade(cls, trade: Optional[Dict[str, Any]]) -> bool:
        if not trade or cls._is_gold_trade(trade):
            return False
        sym = str(trade.get("symbol", "")).upper()
        seg = str(trade.get("segment", "")).upper()
        return "CRUDE" in sym or "NATURAL" in sym or "MCX" in seg or "COMMODITY" in seg

    @classmethod
    def _trade_segment_key(cls, trade: Optional[Dict[str, Any]]) -> str:
        if cls._is_gold_trade(trade):
            return "gold"
        if cls._is_commodity_trade(trade):
            return "commodity"
        sym = str(trade.get("symbol", "")).upper() if trade else ""
        if "SENSEX" in sym or "BSESEN" in sym or (trade and trade.get("segment") == "BSE Cash & F&O"):
            return "sensex"
        return "equity"

    def _include_gold_in_active_pool(self) -> bool:
        return bool(self.gold_trading_enabled or self.gold_blocked_capital > 0)

    @property
    def capital(self) -> float:
        g = self.gold_capital if self._include_gold_in_active_pool() else 0.0
        return round(self.equity_capital + self.commodity_capital + g, 2)

    @capital.setter
    def capital(self, val: float):
        self.equity_capital = float(val)

    @property
    def initial_capital(self) -> float:
        g = self.gold_initial_capital if self._include_gold_in_active_pool() else 0.0
        return round(self.equity_initial_capital + self.commodity_initial_capital + g, 2)

    @initial_capital.setter
    def initial_capital(self, val: float):
        self.equity_initial_capital = float(val)

    @property
    def blocked_capital(self) -> float:
        g = self.gold_blocked_capital if self._include_gold_in_active_pool() else 0.0
        return round(self.equity_blocked_capital + self.commodity_blocked_capital + g, 2)

    @blocked_capital.setter
    def blocked_capital(self, val: float):
        self.equity_blocked_capital = float(val)

    @property
    def available_capital(self) -> float:
        g = self.gold_available_capital if self._include_gold_in_active_pool() else 0.0
        return round(self.equity_available_capital + self.commodity_available_capital + g, 2)

    @available_capital.setter
    def available_capital(self, val: float):
        self.equity_available_capital = float(val)

    @property
    def is_armed(self) -> bool:
        """Returns True if ANY segment is armed in Manual or Automatic mode."""
        return any(
            getattr(self, attr, "Disabled") in ("Manual", "Automatic")
            for attr in ("index_live_mode", "commodity_live_mode", "gold_live_mode")
        )

    @is_armed.setter
    def is_armed(self, val: bool):
        if not val:
            self.index_live_mode = "Disabled"
            self.commodity_live_mode = "Disabled"
            self.gold_live_mode = "Disabled"
        else:
            if getattr(self, "index_live_mode", "Disabled") == "Disabled":
                self.index_live_mode = "Manual"
            if getattr(self, "commodity_live_mode", "Disabled") == "Disabled":
                self.commodity_live_mode = "Manual"

    def set_armed(self, armed: bool) -> bool:
        """Toggles or sets the master live trading arming status."""
        self.is_armed = bool(armed)
        self.save_state()
        state_str = "🟢 ARMED (ACTIVE)" if self.is_armed else "🔴 DISARMED (STANDBY)"
        logger.info(f"⚡ [LIVE ENGINE SAFETY SWITCH] Live Trading is now {state_str}")
        return self.is_armed

    def toggle_armed(self) -> bool:
        """Flips the master safety arming switch."""
        return self.set_armed(not self.is_armed)

    def set_segment_mode(self, segment: str, mode: str) -> Dict[str, Any]:
        """Sets the 3-mode operation ('Disabled', 'Manual', 'Automatic') for a segment."""
        valid_modes = ["Disabled", "Manual", "Automatic"]
        mode_cap = mode.strip().capitalize() if isinstance(mode, str) else ""
        if mode_cap not in valid_modes:
            raise ValueError(f"Invalid mode '{mode}'. Must be one of {valid_modes}")

        seg_key = str(segment or "").strip().lower()
        if seg_key in ("nifty", "equity", "index", "sensex", "bsesen", "bse"):
            self.index_live_mode = mode_cap
            if mode_cap == "Disabled":
                self.recommendations["index"] = None
                self.recommendations["sensex"] = None
        elif seg_key in ("crude", "crudeoil", "mcx", "commodity"):
            self.commodity_live_mode = mode_cap
            if mode_cap == "Disabled":
                self.recommendations["commodity"] = None
        elif seg_key in ("gold", "bullion"):
            self.gold_live_mode = mode_cap
            if mode_cap == "Disabled":
                self.recommendations["gold"] = None
        else:
            raise ValueError(f"Unknown segment '{segment}'. Must be index, sensex, commodity, or gold.")

        self.save_state()
        logger.info(f"⚡ [LIVE SEGMENT MODE] {seg_key.upper()} set to {mode_cap} (Armed: {self.is_armed})")

        # Automatically synchronize broker funds on arming in background to ensure exact capital gating
        if mode_cap in ("Manual", "Automatic"):
            import threading
            threading.Thread(target=self.sync_broker_data, kwargs={"force": False}, daemon=True).start()
        return {
            "segment": seg_key,
            "mode": mode_cap,
            "index_live_mode": self.index_live_mode,
            "commodity_live_mode": self.commodity_live_mode,
            "gold_live_mode": self.gold_live_mode,
            "is_armed": self.is_armed
        }

    def get_active_recommendation(self) -> Optional[Dict[str, Any]]:
        """Returns the primary active recommendation (Index > Commodity > Gold)."""
        if not hasattr(self, "recommendations") or not self.recommendations:
            return None
        for seg in ("index", "commodity", "gold"):
            rec = self.recommendations.get(seg)
            if rec is not None:
                return rec
        return None

    def dismiss_recommendation(self, segment: str) -> Dict[str, Any]:
        """Dismisses an active recommendation."""
        seg_key = str(segment or "").strip().lower()
        if seg_key in ("nifty", "equity", "index"):
            seg_key = "index"
        elif seg_key in ("crude", "crudeoil", "mcx", "commodity"):
            seg_key = "commodity"
        elif seg_key in ("gold", "bullion"):
            seg_key = "gold"
        if hasattr(self, "recommendations") and seg_key in self.recommendations:
            self.recommendations[seg_key] = None
        self.save_state()
        return {"status": "ok", "dismissed_segment": seg_key}

    def enter_recommendation(self, segment: str) -> Dict[str, Any]:
        """
        Executes a live trade entry from a pending AI recommendation in Manual Mode.
        Validates capital and asserts that no trap has disabled the recommendation.
        """
        seg_key = str(segment or "").strip().lower()
        if seg_key in ("nifty", "equity", "index"):
            seg_key = "index"
        elif seg_key in ("sensex", "bsesen", "bse"):
            seg_key = "sensex"
        elif seg_key in ("crude", "crudeoil", "mcx", "commodity"):
            seg_key = "commodity"
        elif seg_key in ("gold", "bullion"):
            seg_key = "gold"
        else:
            raise ValueError(f"Unknown segment '{segment}'. Must be index, sensex, commodity, or gold.")

        rec = self.recommendations.get(seg_key)
        if not rec and seg_key == "index":
            rec = self.recommendations.get("sensex")
        if not rec:
            raise ValueError(f"No active AI recommendation for segment '{seg_key}'")
        if rec.get("is_disabled", False):
            raise ValueError(f"Cannot enter trade: {rec.get('trap_reason', 'Trap detected')}")

        now = datetime.now()
        req_margin = float(rec.get("required_margin") or rec.get("blocked_margin") or 0.0)

        if seg_key in ("index", "sensex"):
            if req_margin > self.equity_available_capital:
                raise ValueError(f"Insufficient funds: Required ₹{req_margin:,.2f}, Available: ₹{self.equity_available_capital:,.2f}")
            self.equity_blocked_capital = round(self.equity_blocked_capital + req_margin, 2)
            self.equity_available_capital = round(self.equity_capital - self.equity_blocked_capital, 2)
            is_sensex = (rec.get("symbol") == "SENSEX" or seg_key == "sensex")
            exec_symbol = "SENSEX" if is_sensex else "NIFTY"
            active_seg_key = "equity"
            seg_name = "BSE Cash & F&O" if is_sensex else "NSE Cash"
        elif seg_key == "commodity":
            if req_margin > self.commodity_available_capital:
                raise ValueError(f"Insufficient funds: Required ₹{req_margin:,.2f}, Available: ₹{self.commodity_available_capital:,.2f}")
            self.commodity_blocked_capital = round(self.commodity_blocked_capital + req_margin, 2)
            self.commodity_available_capital = round(self.commodity_capital - self.commodity_blocked_capital, 2)
            exec_symbol = "CRUDEOIL"
            active_seg_key = "commodity"
            seg_name = "MCX Commodity"
        else:
            if req_margin > self.gold_available_capital:
                raise ValueError(f"Insufficient funds: Required ₹{req_margin:,.2f}, Available: ₹{self.gold_available_capital:,.2f}")
            self.gold_blocked_capital = round(self.gold_blocked_capital + req_margin, 2)
            self.gold_available_capital = round(self.gold_capital - self.gold_blocked_capital, 2)
            exec_symbol = "GOLD"
            active_seg_key = "gold"
            seg_name = "MCX Bullion"

        from trading_engine.adapters.broker_router import get_trading_broker_for_symbol
        exec_broker = get_trading_broker_for_symbol(exec_symbol)

        trade_id = f"LTR_MAN_{now.strftime('%Y%m%d_%H%M%S')}"
        trade_obj = {
            "id": trade_id,
            "trade_id": trade_id,
            "trading_broker": exec_broker,
            "is_manual": True,
            "entry_time": now.strftime("%H:%M:%S"),
            "entry_datetime": now.isoformat(),
            "date": now.strftime("%Y-%m-%d"),
            "day": now.strftime("%A"),
            "symbol": rec.get("symbol", exec_symbol),
            "contract": rec.get("contract", ""),
            "canonical_symbol": rec.get("canonical_symbol", rec.get("contract", "")),
            "expiry_date": rec.get("expiry_date", ""),
            "pricing_source": rec.get("pricing_source", "AI_ESTIMATE"),
            "strike": rec.get("strike", 0.0),
            "option_type": rec.get("option_type", "CE"),
            "trend": rec.get("trend", "BULLISH"),
            "entry_price": rec.get("current_rate", rec.get("entry_rate", 0.0)),
            "entry_rate": rec.get("current_rate", rec.get("entry_rate", 0.0)),
            "current_price": rec.get("current_rate", rec.get("entry_rate", 0.0)),
            "entry_underlying": rec.get("current_spot", rec.get("spot_at_entry", 0.0)),
            "spot_at_entry": rec.get("spot_at_entry", 0.0),
            "benchmark_symbol": exec_symbol,
            "lots": rec.get("lots", 1),
            "units": rec.get("units", rec.get("quantity", 50)),
            "quantity": rec.get("quantity", rec.get("units", 50)),
            "blocked_margin": req_margin,
            "target": rec.get("target_price", 0.0),
            "sl": rec.get("sl_price", 0.0),
            "stop_loss": rec.get("sl_price", 0.0),
            "target_underlying": rec.get("target_underlying", 0.0),
            "sl_underlying": rec.get("sl_underlying", 0.0),
            "tgt_u": rec.get("tgt_u", 0.0),
            "sl_u": rec.get("sl_u", 0.0),
            "trail_trig_u": rec.get("trail_trig_u", 0.0),
            "trail_lock_u": rec.get("trail_lock_u", 0.0),
            "trail_active": False,
            "opt_tgt_pts": rec.get("target_pts", 0.0),
            "opt_sl_pts": rec.get("sl_pts", 0.0),
            "opt_trail_pts": rec.get("opt_trail_pts", 0.0),
            "strategy": rec.get("strategy", "Unified AI Trader"),
            "indicator": rec.get("strategy", "Unified AI Trader"),
            "probability": rec.get("probability", "70%"),
            "unrealized_pnl": 0.0,
            "points_gained": 0.0,
            "points": 0.0,
            "buyer_strength": self.buyer_strength,
            "seller_strength": self.seller_strength,
            "strike_tier": rec.get("strike_tier", "ATM"),
            "delta": rec.get("delta", 0.50),
            "theta": rec.get("theta", 0.0),
            "gamma": rec.get("gamma", 0.0),
            "segment": seg_name,
            "execution_mode": self.execution_mode,
            "broker_status": "PENDING"
        }

        if self.execution_mode == "LIVE":
            order_res = self._place_real_broker_order("BUY", trade_obj)
            if order_res.get("status") != "success":
                # Rollback blocked capital
                if seg_key in ("index", "equity", "sensex"):
                    self.equity_blocked_capital = round(max(0.0, self.equity_blocked_capital - req_margin), 2)
                    self.equity_available_capital = round(self.equity_capital - self.equity_blocked_capital, 2)
                elif seg_key == "commodity":
                    self.commodity_blocked_capital = round(max(0.0, self.commodity_blocked_capital - req_margin), 2)
                    self.commodity_available_capital = round(self.commodity_capital - self.commodity_blocked_capital, 2)
                else:
                    self.gold_blocked_capital = round(max(0.0, self.gold_blocked_capital - req_margin), 2)
                    self.gold_available_capital = round(self.gold_capital - self.gold_blocked_capital, 2)
                raise ValueError(f"Broker rejected live order: {order_res.get('message')}")
            trade_obj["broker_status"] = "FILLED"
            trade_obj["broker_order_id"] = order_res.get("order_id")
        else:
            trade_obj["broker_status"] = "MOCKED_FILLED"

        if not hasattr(self, "active_trades"):
            self.active_trades = {}
        self.active_trades[active_seg_key] = trade_obj
        self._active_trade = trade_obj
        self.recommendations[seg_key] = None
        self.save_state()

        try:
            from trading_engine.adapters.telegram_notifier import default_telegram_notifier
            default_telegram_notifier.send_live_trade_entered(trade_obj)
        except Exception as e:
            logger.error(f"Error sending live trade entered alert to Telegram: {e}")

        logger.info(
            f"⚡ [MANUAL LIVE TRADE ENTERED] {trade_obj['contract']} ({trade_obj['trend']}) @ ₹{trade_obj['entry_price']:.2f} | "
            f"Margin: ₹{req_margin:,.2f} | Target: ₹{trade_obj['target']:.2f} | SL: ₹{trade_obj['sl']:.2f}"
        )
        return trade_obj

    def reset_state(
        self,
        equity_capital: float = 20000.0,
        commodity_capital: float = 50000.0,
        gold_capital: float = 50000.0,
    ):
        """Clears live ledger and resets segregated Index, MCX & Gold account balances."""
        self.equity_initial_capital = float(equity_capital)
        self.equity_capital = float(equity_capital)
        self.equity_blocked_capital = 0.0
        self.equity_available_capital = float(equity_capital)
        self.allocated_fno = float(equity_capital)
        self.available_fno = float(equity_capital)
        self.blocked_fno = 0.0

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
        self.index_live_mode = "Disabled"
        self.commodity_live_mode = "Disabled"
        self.gold_live_mode = "Disabled"
        self.recommendations = {"index": None, "commodity": None, "gold": None}
        self.save_state()
        logger.info(
            f"🔄 [LIVE ENGINE RESET] Ledger cleared. Capital reset to Stock: ₹{equity_capital:,.2f} | "
            f"Crude: ₹{commodity_capital:,.2f} | Gold: ₹{gold_capital:,.2f} (Active Total: ₹{self.capital:,.2f})"
        )

    def load_state(self):
        """Restores persistent live trading portfolio from disk."""
        if STATE_FILE.exists():
            try:
                with open(STATE_FILE, "r") as f:
                    data = json.load(f)
                    self.index_live_mode = str(data.get("index_live_mode", "Disabled"))
                    self.commodity_live_mode = str(data.get("commodity_live_mode", "Disabled"))
                    self.gold_live_mode = str(data.get("gold_live_mode", "Disabled"))
                    self.recommendations = data.get("recommendations", {"index": None, "commodity": None, "gold": None})
                    if bool(data.get("is_armed", False)) and self.index_live_mode == "Disabled" and self.commodity_live_mode == "Disabled":
                        self.index_live_mode = "Manual"
                        self.commodity_live_mode = "Manual"
                    self.strategy = data.get("strategy", self.strategy)
                    self.broker_name = data.get("broker_name", self.broker_name)
                    self.bank_account = str(data.get("bank_account", self.bank_account))
                    self.allocated_fno = float(data.get("allocated_fno", self.allocated_fno))
                    self.blocked_fno = float(data.get("blocked_fno", self.blocked_fno))
                    self.available_fno = float(data.get("available_fno", self.available_fno))

                    self.allocated_commodity = float(data.get("allocated_commodity", self.allocated_commodity))
                    self.blocked_commodity = float(data.get("blocked_commodity", self.blocked_commodity))
                    self.available_commodity = float(data.get("available_commodity", self.available_commodity))

                    self.unallocated_balance = float(data.get("unallocated_balance", self.unallocated_balance))
                    self.total_liquid_funds = float(data.get("total_liquid_funds", self.total_liquid_funds))
                    self.last_broker_sync = data.get("last_broker_sync", self.last_broker_sync)

                    today_str = datetime.now().strftime("%Y-%m-%d")
                    self.api_calls_date = data.get("api_calls_date", today_str)
                    if self.api_calls_date != today_str:
                        self.api_calls_date = today_str
                        self.api_calls_count = 0
                    else:
                        self.api_calls_count = int(data.get("api_calls_count", 4))
                    self.api_quota_limit = int(data.get("api_quota_limit", 5000))

                    self.equity_initial_capital = float(data.get("equity_initial_capital", self.allocated_fno if self.allocated_fno > 0 else 2953.88))
                    self.equity_capital = float(data.get("equity_capital", self.allocated_fno if self.allocated_fno > 0 else 2953.88))
                    self.equity_blocked_capital = float(data.get("equity_blocked_capital", self.blocked_fno))
                    self.equity_available_capital = float(data.get("equity_available_capital", self.available_fno if self.available_fno > 0 else 2953.88))
                    # Hard-gate: If Breeze F&O funds are recorded, never allow stale equity capital to exceed broker funds
                    if self.available_fno > 0:
                        self.equity_available_capital = self.available_fno
                        self.equity_capital = self.allocated_fno
                        self.equity_blocked_capital = self.blocked_fno

                    from trading_engine.adapters.broker_router import get_trading_broker_for_group
                    mcx_broker = get_trading_broker_for_group("mcx")
                    if mcx_broker == "kite" and (self.allocated_commodity <= 0 or self.allocated_commodity == 4414.62):
                        self.allocated_commodity = 5000.0
                        self.available_commodity = 5000.0
                        self.blocked_commodity = 0.0

                    self.commodity_initial_capital = float(data.get("commodity_initial_capital", self.allocated_commodity if self.allocated_commodity > 0 else 5000.0))
                    self.commodity_capital = float(data.get("commodity_capital", self.allocated_commodity if self.allocated_commodity > 0 else 5000.0))
                    self.commodity_blocked_capital = float(data.get("commodity_blocked_capital", self.blocked_commodity))
                    self.commodity_available_capital = float(data.get("commodity_available_capital", self.available_commodity if self.available_commodity > 0 else 5000.0))
                    if self.available_commodity > 0:
                        self.commodity_available_capital = self.available_commodity
                        self.commodity_capital = self.allocated_commodity
                        self.commodity_blocked_capital = self.blocked_commodity

                    self.gold_initial_capital = float(data.get("gold_initial_capital", 50000.0))
                    self.gold_capital = float(data.get("gold_capital", 50000.0))
                    self.gold_blocked_capital = float(data.get("gold_blocked_capital", 0.0))
                    self.gold_available_capital = float(data.get("gold_available_capital", self.gold_capital - self.gold_blocked_capital))

                    self.equity_trading_enabled = bool(data.get("equity_trading_enabled", True))
                    self.commodity_trading_enabled = bool(data.get("commodity_trading_enabled", True))
                    self.gold_trading_enabled = bool(data.get("gold_trading_enabled", False))
                    self.equity_strategy = str(data.get("equity_strategy", self.strategy))
                    self.commodity_strategy = str(data.get("commodity_strategy", self.strategy))
                    self.gold_strategy = str(data.get("gold_strategy", self.strategy))
                    self.equity_blocked_time_slots = data.get("equity_blocked_time_slots", self.blocked_time_slots)
                    self.commodity_blocked_time_slots = data.get("commodity_blocked_time_slots", self.blocked_time_slots)
                    self.gold_blocked_time_slots = data.get("gold_blocked_time_slots", [])
                    self.max_trades_gold = int(data.get("max_trades_gold", 0))
                    self.gold_dynamic_trade_limit = bool(data.get("gold_dynamic_trade_limit", True))
                    self.gold_pause_hours = float(data.get("gold_pause_hours", 2.0))
                    self.gold_pause_reset_at = data.get("gold_pause_reset_at")

                    self.max_trades_per_day = int(data.get("max_trades_per_day", 0))
                    self.max_trades_index = int(data.get("max_trades_index", 0))
                    self.max_trades_commodity = int(data.get("max_trades_commodity", 0))
                    self.index_dynamic_trade_limit = bool(data.get("index_dynamic_trade_limit", True))
                    self.index_pause_hours = float(data.get("index_pause_hours", 2.0))
                    self.index_loss_streak_pause = int(data.get("index_loss_streak_pause", 2))
                    self.index_loss_streak_stop = int(data.get("index_loss_streak_stop", 3))
                    self.commodity_dynamic_trade_limit = bool(data.get("commodity_dynamic_trade_limit", True))
                    self.commodity_pause_hours = float(data.get("commodity_pause_hours", 2.5))
                    self.commodity_loss_streak_pause = int(data.get("commodity_loss_streak_pause", 2))
                    self.commodity_loss_streak_stop = int(data.get("commodity_loss_streak_stop", 3))

                    # Normalize hard limit defaults to 0 (infinite trades) when dynamic or legacy 4/8 was loaded
                    if self.index_dynamic_trade_limit or self.max_trades_index in (4, 8):
                        self.max_trades_index = 0
                    if self.commodity_dynamic_trade_limit or self.max_trades_commodity in (4, 8):
                        self.max_trades_commodity = 0
                    if self.gold_dynamic_trade_limit or self.max_trades_gold in (4, 8):
                        self.max_trades_gold = 0
                    if self.max_trades_per_day in (4, 8):
                        self.max_trades_per_day = 0

                    self.index_pause_reset_at = data.get("index_pause_reset_at")
                    self.commodity_pause_reset_at = data.get("commodity_pause_reset_at")
                    self.blocked_time_slots = data.get("blocked_time_slots", self.blocked_time_slots)

                    self.active_trades = {}
                    if "active_trades" in data and isinstance(data["active_trades"], list):
                        for at in data["active_trades"]:
                            if isinstance(at, dict):
                                seg = self._trade_segment_key(at)
                                self.active_trades[seg] = at
                    elif "active_trade" in data and isinstance(data["active_trade"], dict):
                        at = data["active_trade"]
                        seg = "commodity" if self._is_commodity_trade(at) else "equity"
                        self.active_trades[seg] = at

                    if self.active_trades:
                        self.active_trade = next(iter(self.active_trades.values()))
                        for at in self.active_trades.values():
                            c = at.get("contract")
                            if c:
                                try:
                                    from trading_engine.web.contract_data_manager import resolve_token_for_kite_symbol, _load_instruments
                                    tok, _ = resolve_token_for_kite_symbol(c)
                                    if tok:
                                        for inst in _load_instruments():
                                            if inst.get("instrument_token") == tok:
                                                at["trading_symbol"] = inst.get("tradingsymbol")
                                                break
                                except Exception:
                                    pass
                                self._subscribe_active_contract(c)
                                if at.get("trading_symbol"):
                                    self._subscribe_active_contract(at["trading_symbol"])

                    self.trade_history = data.get("trade_history", [])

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

                    logger.info(f"LiveTradeDaemon: Restored {len(self.trade_history)} trades. Armed: {self.is_armed} | Stock: ₹{self.equity_capital:,.2f} | Crude: ₹{self.commodity_capital:,.2f} (Total: ₹{self.capital:,.2f})")
            except Exception as e:
                logger.error(f"LiveTradeDaemon: Error loading state: {e}")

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

            # 1. First check minute_candles
            cur.execute("""
                SELECT timestamp, open, high, low, close, volume
                FROM minute_candles
                WHERE timestamp >= %s AND symbol IN ('NIFTY', 'NIFTY 50', 'NIFTY-I')
                ORDER BY timestamp ASC
            """, (f"{today_str} 09:15:00+05:30",))
            rows = cur.fetchall()

            # 2. Fallback to tick_data if minute_candles not populated yet
            if not rows:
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

            # 2.5 Ensure we have warmup bars aligned with Backtest (D-01)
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
                    logger.debug(f"LiveTradeDaemon: NIFTY backfill from minute_candles error: {bfe}")

            if rows:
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
                logger.info(f"LiveTradeDaemon: Bootstrapped {len(self.bar_history['NIFTY'])} 1-min NIFTY bars from TimescaleDB.")

            # 3. Bootstrap recent CRUDEOIL bars (last 24h)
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
                    for r in c_rows[-300:]:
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
                    logger.info(f"LiveTradeDaemon: Bootstrapped {len(self.bar_history['CRUDEOIL'])} 1-min CRUDEOIL bars from TimescaleDB.")
            except Exception as ce:
                logger.debug(f"LiveTradeDaemon: CRUDE DB bar bootstrap skipped: {ce}")

            conn.close()
        except Exception as e:
            logger.debug(f"LiveTradeDaemon: DB bar bootstrap skipped: {e}")

        # Fallback: Bootstrap SENSEX 1-minute bars from historical archive if DB had none
        try:
            sensex_csv = DATA_DIR / "historical" / "SENSEX_1min_3years.csv"
            if sensex_csv.exists() and len(self.bar_history.get("SENSEX", [])) < 50:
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
                logger.info(f"LiveTradeDaemon: Bootstrapped {len(self.bar_history['SENSEX'])} 1-min SENSEX bars from archive.")
        except Exception as e:
            logger.debug(f"LiveTradeDaemon: SENSEX bar bootstrap skipped: {e}")

        # Fallback: Bootstrap CRUDEOIL 1-minute bars from historical archive if DB had none or < 50
        try:
            crude_csv = DATA_DIR / "historical" / "CRUDEOIL_1min_3years.csv"
            if crude_csv.exists() and len(self.bar_history.get("CRUDEOIL", [])) < 50:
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
                logger.info(f"LiveTradeDaemon: Bootstrapped {len(self.bar_history['CRUDEOIL'])} 1-min CRUDEOIL bars from archive.")
        except Exception as e:
            logger.debug(f"LiveTradeDaemon: CRUDEOIL archive bootstrap skipped: {e}")

        # Fallback: Bootstrap GOLD 1-minute bars from historical archive
        try:
            gold_csv = DATA_DIR / "historical" / "GOLD_1min_3years.csv"
            if gold_csv.exists() and len(self.bar_history.get("GOLD", [])) < 50:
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
                logger.info(f"LiveTradeDaemon: Bootstrapped {len(self.bar_history['GOLD'])} 1-min GOLD bars from archive.")
        except Exception as e:
            logger.debug(f"LiveTradeDaemon: GOLD archive bootstrap skipped: {e}")

        # Initial evaluation of ML diagnostics for bootstrapped bars
        try:
            for s in ("NIFTY", "SENSEX", "CRUDEOIL", "GOLD"):
                self._update_symbol_ml_score(s)
        except Exception as e:
            logger.debug(f"LiveTradeDaemon: Initial ML score eval error: {e}")

    def save_state(self):
        """Persists live trading state to disk."""
        try:
            payload = {
                "is_armed": self.is_armed,
                "index_live_mode": self.index_live_mode,
                "commodity_live_mode": self.commodity_live_mode,
                "gold_live_mode": self.gold_live_mode,
                "recommendations": self.recommendations,
                "execution_mode": self.execution_mode,
                "broker_name": self.broker_name,
                "bank_account": self.bank_account,
                "allocated_fno": round(self.allocated_fno, 2),
                "blocked_fno": round(self.blocked_fno, 2),
                "available_fno": round(self.available_fno, 2),
                "allocated_commodity": round(self.allocated_commodity, 2),
                "blocked_commodity": round(self.blocked_commodity, 2),
                "available_commodity": round(self.available_commodity, 2),
                "unallocated_balance": round(self.unallocated_balance, 2),
                "total_liquid_funds": round(self.total_liquid_funds, 2),
                "last_broker_sync": self.last_broker_sync,
                "api_calls_count": self.api_calls_count,
                "api_calls_date": self.api_calls_date,
                "api_quota_limit": self.api_quota_limit,
                "strategy": self.strategy,
                # Aggregated Balances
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
                "commodity_capital": round(self.commodity_capital, 2),
                "commodity_initial_capital": round(self.commodity_initial_capital, 2),
                "commodity_blocked_capital": round(self.commodity_blocked_capital, 2),
                "commodity_available_capital": round(self.commodity_available_capital, 2),
                "gold_capital": round(self.gold_capital, 2),
                "gold_initial_capital": round(self.gold_initial_capital, 2),
                "gold_blocked_capital": round(self.gold_blocked_capital, 2),
                "gold_available_capital": round(self.gold_available_capital, 2),
                "equity_trading_enabled": self.equity_trading_enabled,
                "commodity_trading_enabled": self.commodity_trading_enabled,
                "gold_trading_enabled": self.gold_trading_enabled,
                "equity_strategy": self.equity_strategy,
                "commodity_strategy": self.commodity_strategy,
                "gold_strategy": self.gold_strategy,
                "equity_blocked_time_slots": self.equity_blocked_time_slots,
                "commodity_blocked_time_slots": self.commodity_blocked_time_slots,
                "gold_blocked_time_slots": self.gold_blocked_time_slots,
                "max_trades_gold": self.max_trades_gold,
                "gold_dynamic_trade_limit": self.gold_dynamic_trade_limit,
                "gold_pause_hours": self.gold_pause_hours,
                "gold_pause_reset_at": self.gold_pause_reset_at,
                # Limits & Controls
                "max_trades_per_day": self.max_trades_per_day,
                "max_trades_index": self.max_trades_index,
                "max_trades_commodity": self.max_trades_commodity,
                "index_dynamic_trade_limit": self.index_dynamic_trade_limit,
                "index_pause_hours": self.index_pause_hours,
                "index_loss_streak_pause": self.index_loss_streak_pause,
                "index_loss_streak_stop": self.index_loss_streak_stop,
                "commodity_dynamic_trade_limit": self.commodity_dynamic_trade_limit,
                "commodity_pause_hours": self.commodity_pause_hours,
                "commodity_loss_streak_pause": self.commodity_loss_streak_pause,
                "commodity_loss_streak_stop": self.commodity_loss_streak_stop,
                "index_pause_reset_at": self.index_pause_reset_at,
                "commodity_pause_reset_at": self.commodity_pause_reset_at,
                "blocked_time_slots": self.blocked_time_slots,
                "active_trade": self.active_trade,
                "active_trades": list(self.active_trades.values()) if hasattr(self, "active_trades") else ([] if not self.active_trade else [self.active_trade]),
                "trade_history": self.trade_history,
                "updated_at": datetime.now().isoformat()
            }
            with open(STATE_FILE, "w") as f:
                json.dump(payload, f, indent=2, default=str)
        except Exception as e:
            logger.error(f"LiveTradeDaemon: Error saving state: {e}")

    # ── Sub-Second Live Tick Processing ──────────────────────────────────────

    def on_tick(self, tick: Dict[str, Any]):
        """Invoked on every incoming tick from broker WebSocket."""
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

            close_val = float(tick.get("close") or idx.get("prev_close") or 0.0)
            if canon in ("NATURALGAS", "NATGAS") and close_val > 1000.0:
                close_val /= 100.0
            if close_val > 0:
                idx["prev_close"] = round(close_val, 2)
                change_pts = round(ltp - close_val, 2)
                change_pct = round((change_pts / close_val) * 100.0, 2)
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

        # 2. Update Buyer / Seller Strength
        self._update_strength_meter(tick, ltp)

        # 3. Active Position Sub-Second Evaluation
        if (hasattr(self, "active_trades") and self.active_trades) or self.active_trade:
            eval_sym = canon if canon in ("NIFTY", "NIFTY-I", "CRUDEOIL", "NATURALGAS", "GOLD", "BANKNIFTY", "SENSEX") else symbol
            self._evaluate_active_position_tick(eval_sym, ltp, now)

        # 3.5. Real-Time Re-calculation and Trap Detection for AI Recommendations (Manual Mode)
        if hasattr(self, "recommendations") and any(self.recommendations.values()):
            self._evaluate_recommendations_tick(canon, ltp, now)

        # 4. 1-Minute Candle Accumulation
        if canon in ("NIFTY", "NIFTY-I", "CRUDEOIL", "NATURALGAS", "GOLD", "SENSEX"):
            self._accumulate_minute_bar(canon, ltp, int(tick.get("volume", 0) or 0), now)

    def _update_strength_meter(self, tick: Dict[str, Any], ltp: float):
        buy_qty = float(tick.get("buy_qty") or tick.get("bid_qty") or 0)
        sell_qty = float(tick.get("sell_qty") or tick.get("ask_qty") or 0)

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
            self.buyer_strength = round(0.85 * self.buyer_strength + 0.15 * ratio, 1)
            self.seller_strength = round(100.0 - self.buyer_strength, 1)
        else:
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
            is_gold = self._is_gold_trade(pos)
            is_comm = self._is_commodity_trade(pos)

            if is_gold:
                # MCX Bullion (Gold) Position Evaluation via shared SSOT rules
                cfg = self.strategy_evaluator.GOLD_CONFIG
                if symbol == pos_sym or symbol in ("GOLD", "GOLDM", "SILVER"):
                    underlying_px = ltp
                    pos["current_underlying"] = underlying_px
                    trend = pos.get("trend", "BULLISH")
                    u_entry = pos.get("entry_underlying", pos.get("spot_at_entry", underlying_px))

                    ex = self.strategy_evaluator.evaluate_gold_position_exit(
                        entry_u=u_entry,
                        direction=trend,
                        trail_active=bool(pos.get("trail_active")),
                        high_px=underlying_px,
                        low_px=underlying_px,
                        close_px=underlying_px,
                        now=now,
                        pos_overrides=pos,
                    )
                    if ex["trail_activated"]:
                        pos["trail_active"] = True
                        pos["sl_underlying"] = ex["new_sl_underlying"]
                        pos["sl"] = round(pos["entry_price"] + ex["opt_trail_pts"], 2)
                        logger.info(
                            f"🛡️ [LIVE GOLD TRAILING SL ACTIVATED] Gain +{ex['curr_u_gain']:.1f} pts | "
                            f"SL secured at ₹{pos['sl_underlying']:.2f} (+{ex['opt_trail_pts']} pts opt)"
                        )

                    if ex["exit_reason"]:
                        opt_exit_pts = ex["exit_opt_pts"]
                        self._close_active_trade(
                            reason=ex["exit_reason"],
                            exit_price=pos["entry_price"] + opt_exit_pts,
                            exit_time=now,
                            opt_pts=opt_exit_pts,
                            trade_to_close=pos
                        )
                        continue

                    pts_opt = ex["est_opt_pts"]
                    if not pos.get("has_live_option_tick"):
                        pos["current_price"] = round(pos["entry_price"] + pts_opt, 2)
                        pos["points_gained"] = pts_opt
                        pos["points"] = pts_opt
                        pos["unrealized_pnl"] = round(pts_opt * pos["units"], 2)

                elif symbol == contract_sym or symbol.replace(" ", "").upper() == contract_sym.replace(" ", "").upper() or symbol == pos.get("trading_symbol"):
                    if self.strategy_evaluator.apply_live_option_tick_recalibration(pos, ltp, sl_pct=self.sl_pct, tgt_pct=self.tgt_pct):
                        self.gold_blocked_capital = pos.get("blocked_margin", self.gold_blocked_capital)
                        self.gold_available_capital = round(self.gold_capital - self.gold_blocked_capital, 2)
                        logger.info(
                            f"🔄 [LIVE GOLD RE-ANCHORED] {contract_sym} entry adjusted to first live tick ₹{ltp:.2f} | "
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
                            f"🛡️ [LIVE GOLD TRAILING SL ACTIVATED] {contract_sym} +{pts_opt:.1f} pts | "
                            f"SL locked at ₹{pos['sl']:.2f} (+{pos.get('opt_trail_pts', cfg['opt_trail_pts']):.0f} pts Option)"
                        )
                    if exit_reason:
                        self._close_active_trade(
                            reason=exit_reason,
                            exit_price=ltp,
                            exit_time=now,
                            opt_pts=pts_opt,
                            trade_to_close=pos
                        )
                        continue

            elif is_comm:
                # MCX Commodity Tick evaluation via shared SSOT rules
                cfg = self.strategy_evaluator.CRUDE_CONFIG
                pos_sym = pos.get("symbol", "")
                if symbol in ("CRUDEOIL", "NATURALGAS", pos_sym):
                    entry_u = pos.get("entry_underlying", pos.get("spot_at_entry", ltp))
                    cur_u = ltp
                    pos["current_underlying"] = cur_u

                    ex = self.strategy_evaluator.evaluate_crude_position_exit(
                        entry_u=entry_u,
                        direction=pos.get("trend", "BULLISH"),
                        trail_active=bool(pos.get("trail_active")),
                        high_px=cur_u,
                        low_px=cur_u,
                        close_px=cur_u,
                        now=now,
                        pos_overrides=pos,
                    )
                    if ex["trail_activated"]:
                        pos["trail_active"] = True
                        pos["sl_underlying"] = ex["new_sl_underlying"]
                        pos["sl"] = round(pos["entry_price"] + ex["opt_trail_pts"], 2)
                        logger.info(
                            f"🛡️ [LIVE CRUDE TRAILING SL ACTIVATED] Gain +{ex['curr_u_gain']:.1f} pts | "
                            f"SL secured at ₹{pos['sl_underlying']:.2f} (+3 pts opt)"
                        )

                    if ex["exit_reason"]:
                        opt_exit_pts = ex["exit_opt_pts"]
                        self._close_active_trade(
                            reason=ex["exit_reason"],
                            exit_price=pos["entry_price"] + opt_exit_pts,
                            exit_time=now,
                            opt_pts=opt_exit_pts,
                            trade_to_close=pos
                        )
                        continue

                    est_opt_pts = ex["est_opt_pts"]
                    opt_cur = max(5.0, round(pos["entry_price"] + est_opt_pts, 2))
                    if not pos.get("has_live_option_tick"):
                        pos["current_price"] = opt_cur
                        pos["unrealized_pnl"] = round(est_opt_pts * pos["units"], 2)
                        pos["points_gained"] = est_opt_pts
                        pos["points"] = est_opt_pts

                elif symbol == contract_sym or symbol.replace(" ", "").upper() == contract_sym.replace(" ", "").upper() or symbol == pos.get("trading_symbol"):
                    if self.strategy_evaluator.apply_live_option_tick_recalibration(pos, ltp, sl_pct=self.sl_pct, tgt_pct=self.tgt_pct):
                        self.commodity_blocked_capital = pos.get("blocked_margin", self.commodity_blocked_capital)
                        self.commodity_available_capital = round(self.commodity_capital - self.commodity_blocked_capital, 2)
                        logger.info(
                            f"🔄 [LIVE MCX RE-ANCHORED] {contract_sym} entry adjusted to first live tick ₹{ltp:.2f} | "
                            f"TGT: ₹{pos['target']} | SL: ₹{pos['sl']}"
                        )
                        self.save_state()
                        continue

                    pos["has_live_option_tick"] = True
                    pos["current_price"] = ltp
                    opt_pts = round(ltp - pos["entry_price"], 2)
                    pos["unrealized_pnl"] = round(opt_pts * pos["units"], 2)
                    pos["points_gained"] = opt_pts
                    pos["points"] = opt_pts

                    exit_reason, trail_new = self.strategy_evaluator.evaluate_commodity_option_tick(pos, ltp, cfg)
                    if trail_new:
                        logger.info(
                            f"🛡️ [LIVE MCX TRAILING SL ACTIVATED] {contract_sym} +{opt_pts:.1f} pts | "
                            f"SL locked at ₹{pos['sl']:.2f} (+{pos.get('opt_trail_pts', cfg['opt_trail_pts']):.0f} pts Option)"
                        )
                    if exit_reason:
                        self._close_active_trade(
                            reason=exit_reason,
                            exit_price=ltp,
                            exit_time=now,
                            opt_pts=opt_pts,
                            trade_to_close=pos
                        )
                        continue
            elif pos_sym in ("SENSEX", "BSESEN") or "SENSEX" in contract_sym or "BSESEN" in contract_sym or pos.get("segment") == "BSE Cash & F&O":
                cfg = self.strategy_evaluator.SENSEX_CONFIG
                if symbol in ("SENSEX", "BSESEN"):
                    underlying_px = ltp
                    pos["current_underlying"] = underlying_px
                    trend = pos.get("trend", "BULLISH")
                    u_entry = pos.get("entry_underlying", pos.get("spot_at_entry", underlying_px))

                    ex = self.strategy_evaluator.evaluate_sensex_position_exit(
                        entry_u=u_entry,
                        direction=trend,
                        trail_active=bool(pos.get("trail_active")),
                        high_px=underlying_px,
                        low_px=underlying_px,
                        close_px=underlying_px,
                        now=now,
                        pos_overrides=pos,
                    )
                    if ex["trail_activated"]:
                        pos["trail_active"] = True
                        pos["sl_underlying"] = ex["new_sl_underlying"]
                        pos["sl"] = round(pos["entry_price"] + ex["opt_trail_pts"], 2)
                        logger.info(
                            f"🛡️ [LIVE SENSEX TRAILING SL ACTIVATED] Underlying gain +{ex['curr_u_gain']:.1f} pts "
                            f">= {pos.get('trail_trig_u', cfg['trail_trig_u'])} pts. SL secured at ₹{pos['sl_underlying']:.2f} (+{ex['opt_trail_pts']} pts opt)"
                        )

                    if ex["exit_reason"]:
                        opt_exit_pts = ex["exit_opt_pts"]
                        self._close_active_trade(
                            reason=ex["exit_reason"],
                            exit_price=pos["entry_price"] + opt_exit_pts,
                            exit_time=now,
                            opt_pts=opt_exit_pts,
                            trade_to_close=pos
                        )
                        continue

                    pts_opt = ex["est_opt_pts"]
                    if not pos.get("has_live_option_tick"):
                        pos["current_price"] = round(pos["entry_price"] + pts_opt, 2)
                        pos["points_gained"] = pts_opt
                        pos["points"] = pts_opt
                        pos["unrealized_pnl"] = round(pts_opt * pos["units"], 2)

                elif symbol == contract_sym or symbol.replace(" ", "").upper() == contract_sym.replace(" ", "").upper() or symbol == pos.get("trading_symbol"):
                    if self.strategy_evaluator.apply_live_option_tick_recalibration(pos, ltp, sl_pct=self.sl_pct, tgt_pct=self.tgt_pct):
                        self.equity_blocked_capital = pos.get("blocked_margin", self.equity_blocked_capital)
                        self.equity_available_capital = round(self.equity_capital - self.equity_blocked_capital, 2)
                        logger.info(
                            f"🔄 [LIVE SENSEX RE-ANCHORED] {contract_sym} entry adjusted to first live tick ₹{ltp:.2f} | "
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

                    exit_reason, exit_px, trail_new = self.strategy_evaluator.evaluate_sensex_option_tick(pos, ltp, cfg)
                    if trail_new:
                        logger.info(
                            f"🛡️ [LIVE SENSEX TRAILING SL ACTIVATED] {contract_sym} +{pts_opt:.1f} pts | "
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
                # NSE Equity Option evaluation
                opt_ltp = pos.get("current_price", pos["entry_price"])
                contract_clean = contract_sym.replace(" ", "").upper()
                symbol_clean = symbol.replace(" ", "").upper()
                if symbol == contract_sym or symbol_clean == contract_clean or symbol == pos.get("trading_symbol"):
                    if self.strategy_evaluator.apply_live_option_tick_recalibration(pos, ltp, sl_pct=self.sl_pct, tgt_pct=self.tgt_pct):
                        self.equity_blocked_capital = pos.get("blocked_margin", self.equity_blocked_capital)
                        self.equity_available_capital = round(self.equity_capital - self.equity_blocked_capital, 2)
                        logger.info(
                            f"🔄 [LIVE EQUITY RE-ANCHORED] {contract_sym} entry adjusted to first live tick ₹{ltp:.2f} | "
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
                    if not bus_px:
                        bus_px = get_live_price_from_bus(contract_clean)
                    if bus_px and float(bus_px) > 0:
                        pos["has_live_option_tick"] = True
                        pos["last_real_option_tick"] = now.isoformat()
                        opt_ltp = float(bus_px)
                    else:
                        # Strictly NEVER evaluate option Target or SL using naive synthetic delta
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
                exit_reason, exit_px, trail_new = self.strategy_evaluator.evaluate_nifty_option_tick(pos, opt_ltp)
                if trail_new:
                    logger.info(f"🛡️ [LIVE TRAIL STAGE {pos.get('trailing_stage', 0)}] {contract_sym} SL moved to ₹{pos['sl']:.2f}")
                if exit_reason:
                    self._close_active_trade(reason=exit_reason, exit_price=exit_px, exit_time=now, trade_to_close=pos)
                    continue

                # Auto Square-Off at 15:15 IST
                if now.hour == 15 and now.minute >= 15:
                    self._close_active_trade(reason="15:15 Auto Square-Off", exit_price=opt_ltp, exit_time=now, trade_to_close=pos)
                    continue

    def _evaluate_recommendations_tick(self, symbol: str, ltp: float, now: datetime):
        """
        Continuously re-calculates Target & SL on every price tick and monitors for trap conditions.
        If a trap is detected, disables trade entry while keeping recommendation visible in UI.
        """
        for seg_key, rec in list(self.recommendations.items()):
            if not rec:
                continue

            rec_sym = rec.get("symbol", "")
            is_matching = False
            if seg_key in ("index", "sensex") and symbol in ("NIFTY", "NIFTY 50", "NIFTY-I", "SENSEX", "BSESEN"):
                is_matching = True
            elif seg_key == "commodity" and symbol in ("CRUDEOIL", "CRUDE", "NATURALGAS"):
                is_matching = True
            elif seg_key == "gold" and symbol in ("GOLD", "GOLDM", "SILVER"):
                is_matching = True
            elif symbol == rec.get("contract") or symbol == rec.get("canonical_symbol"):
                is_matching = True

            if not is_matching:
                continue

            # Update recent bars if available
            if rec_sym in self.bar_history:
                rec["recent_bars"] = list(self.bar_history[rec_sym])[-20:]

            # Price re-calculation
            if symbol == rec.get("contract") or symbol == rec.get("canonical_symbol"):
                cur_rate = round(ltp, 2)
            else:
                spot_diff = ltp - float(rec.get("spot_at_entry", ltp))
                delta = float(rec.get("delta", 0.50))
                if rec.get("direction") in ("CALL", "CE", "BUY_CE", "BULLISH"):
                    cur_rate = round(float(rec.get("entry_rate", 0.0)) + (spot_diff * delta), 2)
                else:
                    cur_rate = round(float(rec.get("entry_rate", 0.0)) - (spot_diff * delta), 2)
                cur_rate = max(0.50, cur_rate)
                rec["current_spot"] = round(ltp, 2)

            rec["current_rate"] = cur_rate
            tgt_pts = float(rec.get("target_pts", 0.0))
            sl_pts = float(rec.get("sl_pts", 0.0))
            if tgt_pts > 0 and sl_pts > 0:
                rec["target_price"] = round(cur_rate + tgt_pts, 2)
                rec["sl_price"] = round(max(0.05, cur_rate - sl_pts), 2)
                rec["required_margin"] = round(cur_rate * int(rec.get("quantity", 50)), 2)

            # Update strength & volume metrics
            rec["buyer_strength"] = round(float(self.buyer_strength), 1)
            rec["seller_strength"] = round(float(self.seller_strength), 1)
            if rec_sym in self.indices and "volume" in self.indices[rec_sym]:
                rec["volume"] = self.indices[rec_sym]["volume"]

            # Trap / Wrong Entry Monitoring
            if not rec.get("is_disabled", False):
                trap_detected = False
                trap_reason = ""

                # Condition 1: Option price breached initial entry SL
                init_sl = float(rec.get("initial_sl_price") or (float(rec.get("entry_rate", 0.0)) - sl_pts))
                if cur_rate <= init_sl:
                    trap_detected = True
                    trap_reason = f"Option price (₹{cur_rate:.2f}) breached initial protective SL (₹{init_sl:.2f}) before entry"

                # Condition 2: Underlying spot breached support/resistance SL
                sl_u = float(rec.get("sl_underlying", 0.0))
                if sl_u > 0:
                    if rec.get("direction") in ("CALL", "CE", "BUY_CE", "BULLISH") and ltp <= sl_u:
                        trap_detected = True
                        trap_reason = f"Spot price (₹{ltp:.2f}) broke below key support SL (₹{sl_u:.2f})"
                    elif rec.get("direction") in ("PUT", "PE", "BUY_PE", "BEARISH") and ltp >= sl_u:
                        trap_detected = True
                        trap_reason = f"Spot price (₹{ltp:.2f}) broke above key resistance SL (₹{sl_u:.2f})"

                # Condition 3: Real Capital Affordability Check against live available balance
                eff_avail = self.available_fno if (seg_key == "index" and self.available_fno > 0) else float(rec.get("available_capital", 50000.0))
                req_margin = float(rec.get("required_margin", 0.0))
                if req_margin > eff_avail:
                    trap_detected = True
                    trap_reason = f"Insufficient capital: Required ₹{req_margin:,.2f} exceeds available margin ₹{eff_avail:,.2f}"

                # Condition 4: Institutional Order Flow Collapse (extreme threshold <= 20%)
                if rec.get("direction") in ("CALL", "CE", "BUY_CE", "BULLISH") and self.buyer_strength <= 20.0:
                    trap_detected = True
                    trap_reason = f"Buyer exhaustion: Buyer flow collapsed to {self.buyer_strength:.0f}% (<= 20% threshold)"
                elif rec.get("direction") in ("PUT", "PE", "BUY_PE", "BEARISH") and self.seller_strength <= 20.0:
                    trap_detected = True
                    trap_reason = f"Seller exhaustion: Seller flow collapsed to {self.seller_strength:.0f}% (<= 20% threshold)"

                # Condition 5: Signal Stale / Expiration (> 20 minutes)
                try:
                    created_dt = datetime.fromisoformat(rec.get("created_at", now.isoformat()))
                    elapsed_mins = (now - created_dt).total_seconds() / 60.0
                    if elapsed_mins > 20.0:
                        trap_detected = True
                        trap_reason = f"Signal validity window expired ({int(elapsed_mins)}m > 20m limit)"
                except Exception:
                    pass

                if trap_detected:
                    rec["is_disabled"] = True
                    rec["trap_reason"] = trap_reason
                    rec["disabled_at"] = now.isoformat()
                    logger.warning(f"🚫 [AI RECOMMENDATION TRAP DETECTED] {rec['contract']}: {trap_reason}. Entry safely DISABLED.")
                    try:
                        from trading_engine.adapters.telegram_notifier import default_telegram_notifier
                        default_telegram_notifier.send_trap_warning(rec, trap_reason)
                    except Exception as e:
                        logger.error(f"Error sending trap warning to Telegram: {e}")

    def _accumulate_minute_bar(self, symbol: str, ltp: float, volume: int, now: datetime):
        """Rolls incoming ticks into 1-minute OHLCV candles with strict thread-safe bar-close gating."""
        minute_key = now.strftime("%Y-%m-%d %H:%M:00")
        closed_bar = None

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
            else:
                current_bar["high"] = max(current_bar["high"], ltp)
                current_bar["low"] = min(current_bar["low"], ltp)
                current_bar["close"] = ltp
                current_bar["volume"] = max(current_bar["volume"], volume)

        if closed_bar is not None:
            self._on_minute_candle_close(symbol, closed_bar, now)

    def _update_symbol_ml_score(self, symbol: str):
        """Calculates and updates real-time ML score metrics in self.indices for the symbol."""
        if not hasattr(self, "indices"):
            return
        canon = "NIFTY" if symbol in ("NIFTY", "NIFTY 50", "NIFTY-I") else ("SENSEX" if symbol in ("SENSEX", "BSESEN") else ("CRUDEOIL" if symbol in ("CRUDEOIL", "CRUDE") else ("GOLD" if symbol in ("GOLD", "GOLDM") else symbol)))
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
            except Exception as e:
                logger.debug(f"LiveTradeDaemon: ML score update error for {symbol}: {e}")

    def _on_minute_candle_close(self, symbol: str, bar: Dict[str, Any], now: datetime):
        with self._bar_lock:
            if symbol not in self.bar_history:
                self.bar_history[symbol] = []
            if self.bar_history[symbol] and self.bar_history[symbol][-1].get("timestamp") == bar.get("timestamp"):
                return
            if symbol in ("NIFTY", "NIFTY 50"):
                from trading_engine.core.trading_rules import sanitize_nifty_bar
                _prev_cl = float(self.bar_history[symbol][-1]["close"]) if self.bar_history[symbol] else None
                bar, _ = sanitize_nifty_bar(bar, prev_close=_prev_cl)
            self.bar_history[symbol].append(bar)
            from trading_engine.core.trading_rules import get_warmup_bar_limits
            _, _max_hist = get_warmup_bar_limits(symbol)
            while len(self.bar_history[symbol]) > _max_hist:
                self.bar_history[symbol].pop(0)

        # Operational visibility log
        if symbol in ("NIFTY", "NIFTY 50", "CRUDEOIL"):
            logger.info(f"📊 [LIVE ENGINE - 1-MIN BAR] {symbol} @ {now.strftime('%H:%M:%S')} | O:{bar['open']} H:{bar['high']} L:{bar['low']} C:{bar['close']} | Armed: {self.is_armed}")

        # Update Real-time ML Diagnostics on Instrument Card
        self._update_symbol_ml_score(symbol)

        # If all live segments are DISARMED, do not evaluate execution
        if not self.is_armed:
            return

        # ── Branch A0: MCX Gold Evaluation (GOLD) ─
        if symbol in ("GOLD", "GOLDM", "SILVER", "SILVERM"):
            if self.gold_live_mode == "Disabled" or not getattr(self, "gold_trading_enabled", True):
                return
            if not self.is_market_open("MCX Bullion"):
                return
            if not (hasattr(self.strategy_evaluator, "is_gold_entry_window_open") and self.strategy_evaluator.is_gold_entry_window_open(now)) and not (hasattr(self.strategy_evaluator, "can_enter_gold") and self.strategy_evaluator.can_enter_gold(now)):
                return
            hm = now.strftime("%H:%M")
            for slot in getattr(self, "gold_blocked_time_slots", []):
                if isinstance(slot, (list, tuple)) and len(slot) >= 2 and slot[0] <= hm < slot[1]:
                    return
                elif isinstance(slot, dict) and "start" in slot and "end" in slot and slot["start"] <= hm < slot["end"]:
                    return
            if hasattr(self, "active_trades") and "gold" in self.active_trades:
                return
            cooldown_secs = self.strategy_evaluator.GOLD_CONFIG.get("cooldown_seconds", 300)
            if getattr(self, "last_gold_exit_time", None):
                secs_since = (now - self.last_gold_exit_time).total_seconds()
                if secs_since < cooldown_secs:
                    return
            today_str = now.strftime("%Y-%m-%d")
            allowed, reason, gold_status = self.check_gold_dynamic_trade_allowed(now, today_str)
            if not allowed:
                logger.debug(f"LiveTradeDaemon: Gold trade gated: {reason}")
                return

            self._evaluate_gold_strategy_signal(symbol, now)
            return

        # ── Branch A: MCX Commodity Evaluation (CRUDEOIL) ────────────────
        if symbol in ("CRUDEOIL", "NATURALGAS"):
            if self.commodity_live_mode == "Disabled" or not getattr(self, "commodity_trading_enabled", True):
                return
            if not self.is_market_open("MCX Commodity"):
                return
            if not self.strategy_evaluator.is_crude_entry_window_open(now):
                return
            hm = now.strftime("%H:%M")
            for slot in getattr(self, "commodity_blocked_time_slots", []):
                if isinstance(slot, (list, tuple)) and len(slot) >= 2 and slot[0] <= hm < slot[1]:
                    return
                elif isinstance(slot, dict) and "start" in slot and "end" in slot and slot["start"] <= hm < slot["end"]:
                    return
            if hasattr(self, "active_trades") and "commodity" in self.active_trades:
                return
            cooldown_secs = self.strategy_evaluator.CRUDE_CONFIG["cooldown_seconds"]
            if self.last_crude_exit_time:
                secs_since = (now - self.last_crude_exit_time).total_seconds()
                if secs_since < cooldown_secs:
                    return
            # Dynamic Commodity Trade Gating (Profit: unlimited | 2-Loss: 2.5h pause | 3-Loss: stop)
            today_str = now.strftime("%Y-%m-%d")
            allowed, reason, comm_status = self.check_commodity_dynamic_trade_allowed(now, today_str)
            if not allowed:
                logger.debug(f"LiveTradeDaemon: Commodity trade gated: {reason}")
                return

            self._evaluate_commodity_strategy_signal(symbol, now)
            return

        # ── Branch C: BSE Equity Evaluation (SENSEX) ─────────────────────
        if symbol in ("SENSEX", "BSESEN"):
            if self.index_live_mode == "Disabled" or not getattr(self, "equity_trading_enabled", True):
                return
            if not self.is_market_open("BSE Cash"):
                return
            if not self.strategy_evaluator.is_sensex_entry_window_open(now):
                return
            if hasattr(self, "active_trades") and ("equity" in self.active_trades or "sensex" in self.active_trades):
                return

            hm = now.strftime("%H:%M")
            for slot in getattr(self, "equity_blocked_time_slots", self.blocked_time_slots):
                if isinstance(slot, (list, tuple)) and len(slot) >= 2:
                    if slot[0] <= hm < slot[1]:
                        return
                elif isinstance(slot, dict) and "start" in slot and "end" in slot:
                    if slot["start"] <= hm < slot["end"]:
                        return

            if self.last_equity_exit_time:
                mins_since = (now - self.last_equity_exit_time).total_seconds() / 60.0
                if mins_since < 15.0:
                    return

            today_str = now.strftime("%Y-%m-%d")
            allowed, reason, idx_status = self.check_index_dynamic_trade_allowed(now, today_str)
            if not allowed:
                logger.debug(f"LiveTradeDaemon: SENSEX trade gated: {reason}")
                return

            self._evaluate_sensex_strategy_signal(symbol, now)
            return

        # ── Branch B: NSE Equity Evaluation (NIFTY) ──────────────────────
        if symbol not in ("NIFTY", "NIFTY 50"):
            return
        if self.index_live_mode == "Disabled" or not getattr(self, "equity_trading_enabled", True):
            return
        if not self.is_market_open("NSE Cash"):
            return
        if hasattr(self, "active_trades") and ("equity" in self.active_trades or "index" in self.active_trades):
            _eq_pos = self.active_trades.get("equity") or self.active_trades.get("index")
            from trading_engine.core.sync_switches import load_sync_switches, is_switch_enabled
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
                    return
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
            if load_sync_switches().get("e04_nifty_bar_eod_squareoff", True) and (now.hour > 15 or (now.hour == 15 and now.minute >= 15)):
                if _eq_pos and _eq_pos.get("symbol") == "NIFTY":
                    _cur_opt = float(_eq_pos.get("current_price") or _eq_pos["entry_price"])
                    self._close_active_trade(
                        reason="15:15 Auto Square-Off",
                        exit_price=_cur_opt,
                        exit_time=now,
                        trade_to_close=_eq_pos,
                    )
            return

        hm = now.strftime("%H:%M")
        for slot in getattr(self, "equity_blocked_time_slots", self.blocked_time_slots):
            if isinstance(slot, (list, tuple)) and len(slot) >= 2:
                if slot[0] <= hm < slot[1]:
                    return
            elif isinstance(slot, dict) and "start" in slot and "end" in slot:
                if slot["start"] <= hm < slot["end"]:
                    return

        if now.hour > 15 or (now.hour == 15 and now.minute >= 10):
            return

        _nifty_exit_dt = getattr(self, "last_nifty_exit_time", None)
        if _nifty_exit_dt:
            mins_since = (now - _nifty_exit_dt).total_seconds() / 60.0
            if mins_since < 15.0:
                return

        # Dynamic Index Trade Gating (Profit: unlimited | 2-Loss: lockdown | 3-Loss: stop)
        today_str = now.strftime("%Y-%m-%d")
        allowed, reason, idx_status = self.check_index_dynamic_trade_allowed(now, today_str)
        if not allowed:
            logger.debug(f"LiveTradeDaemon: Index trade gated: {reason}")
            return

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
                            f"🧪 [OPTVIX-SF LIVE SIGNAL] {sig_res['direction']} | Spot: {sig_res['spot_price']:.2f} | "
                            f"P={p_dir:.3f} | T={sig_res['target_pts']} SL={sig_res['sl_pts']} | Trail=OFF"
                        )
                        if self.index_live_mode == "Automatic":
                            self._open_live_trade(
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
                        elif self.index_live_mode == "Manual":
                            self._create_ai_recommendation(
                                segment="index",
                                direction=sig_res["direction"],
                                strategy_name="Opt+VIX Scale-Free CFG2",
                                probability=f"{p_dir*100:.1f}%",
                                spot_price=float(sig_res["spot_price"]),
                                now=now,
                            )
            except Exception as e:
                logger.warning(f"Opt+VIX-SF Live evaluation error: {e}")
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
                        f"🎯 [NMS 3M LIVE SIGNAL] {_nms_res['direction']} | ATR%: {_nms_res['atr_pct']}% | OptPx: ₹{_nms_res['entry_price']:.2f}"
                    )
                    if self.index_live_mode == "Automatic":
                        self._open_live_trade(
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
                    elif self.index_live_mode == "Manual":
                        self._create_ai_recommendation(
                            segment="index",
                            direction=_nms_res["direction"],
                            strategy_name="NMS_SUPERTREND_3M",
                            probability=f"ATR {_nms_res['atr_pct']}%",
                            spot_price=spot_px,
                            now=now,
                        )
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
                        f"🎯 [SNIPER V2 LIVE SIGNAL] {_snp_res['strategy_name']} | Spot: {_snp_res['spot_price']:.2f}"
                    )
                    if self.index_live_mode == "Automatic":
                        self._open_live_trade(
                            direction="CALL",
                            strategy_name=_snp_res["strategy_name"],
                            probability=f"SNIPER {_snp_res['trigger']}",
                            spot_price=float(_snp_res["spot_price"]),
                            now=now,
                        )
                        if getattr(self, "active_trade", None) and str(self.active_trade.get("strategy", "")).startswith("MULTI_EDGE_SNIPER_V2"):
                            self.active_trade["target"] = 99999.0
                            self.active_trade["sl"] = 0.05
                    elif self.index_live_mode == "Manual":
                        self._create_ai_recommendation(
                            segment="index",
                            direction="CALL",
                            strategy_name=_snp_res["strategy_name"],
                            probability=f"SNIPER {_snp_res['trigger']}",
                            spot_price=float(_snp_res["spot_price"]),
                            now=now,
                        )
            return

        nifty_bars = self.bar_history.get("NIFTY") or self.bar_history.get("NIFTY 50") or []
        fut_bars = self.bar_history.get("NIFTY-I") or []
        sig = self.strategy_evaluator.evaluate_nifty(nifty_bars, fut_bars=fut_bars)
        if sig:
            logger.info(f"🎯 [LIVE SIGNAL DETECTED] Setup: {sig.strategy_name} | Direction: {sig.direction} | Spot: {sig.spot_price:.2f} | Prob: {sig.probability_pct}")
            if self.index_live_mode == "Automatic":
                self._open_live_trade(
                    direction=sig.direction,
                    strategy_name=sig.strategy_name,
                    probability=sig.probability_pct,
                    spot_price=sig.spot_price,
                    now=now
                )
            elif self.index_live_mode == "Manual":
                self._create_ai_recommendation(
                    segment="index",
                    direction=sig.direction,
                    strategy_name=sig.strategy_name,
                    probability=sig.probability_pct,
                    spot_price=sig.spot_price,
                    now=now
                )

    def _evaluate_sensex_strategy_signal(self, symbol: str, now: datetime):
        """Evaluates Dual XGBoost + Macro setups for BSE SENSEX."""
        bars = self.bar_history.get(symbol) or self.bar_history.get("SENSEX") or []
        sig = self.strategy_evaluator.evaluate_sensex(bars)
        if sig:
            logger.info(f"🎯 [LIVE SENSEX SIGNAL DETECTED] Setup: {sig.strategy_name} | Direction: {sig.direction} | Spot: {sig.spot_price:.2f} | Prob: {sig.probability_pct}")
            if self.index_live_mode == "Automatic":
                self._open_sensex_live_trade(
                    direction=sig.direction,
                    strategy_name=sig.strategy_name,
                    probability=sig.probability_pct,
                    spot_price=sig.spot_price,
                    now=now
                )
            elif self.index_live_mode == "Manual":
                self._create_ai_recommendation(
                    segment="sensex",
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
                logger.info(f"🎯 [LIVE COMMODITY SIGNAL DETECTED] Setup: {sig.strategy_name} | Direction: {sig.direction} | Spot: {sig.spot_price:.2f} | Prob: {sig.probability_pct}")
                if self.commodity_live_mode == "Automatic":
                    self._execute_commodity_live_entry(
                        symbol=symbol,
                        direction=sig.direction,
                        strategy_name=sig.strategy_name,
                        probability=sig.probability_pct,
                        current_price=sig.spot_price,
                        now=now
                    )
                elif self.commodity_live_mode == "Manual":
                    self._create_ai_recommendation(
                        segment="commodity",
                        direction=sig.direction,
                        strategy_name=sig.strategy_name,
                        probability=sig.probability_pct,
                        spot_price=sig.spot_price,
                        now=now
                    )

    def _evaluate_gold_strategy_signal(self, symbol: str, now: datetime):
        """Evaluates setups for MCX Gold Bullion via Unified Strategy Evaluator."""
        bars = self.bar_history.get(symbol) or []
        sig = self.strategy_evaluator.evaluate_gold(bars)
        if sig:
            logger.info(f"🎯 [LIVE GOLD SIGNAL DETECTED] Setup: {sig.strategy_name} | Direction: {sig.direction} | Spot: {sig.spot_price:.2f} | Prob: {sig.probability_pct}")
            if self.gold_live_mode == "Automatic":
                self._execute_gold_live_entry(
                    symbol=symbol,
                    direction=sig.direction,
                    strategy_name=sig.strategy_name,
                    probability=sig.probability_pct,
                    current_price=sig.spot_price,
                    now=now
                )
            elif self.gold_live_mode == "Manual":
                self._create_ai_recommendation(
                    segment="gold",
                    direction=sig.direction,
                    strategy_name=sig.strategy_name,
                    probability=sig.probability_pct,
                    spot_price=sig.spot_price,
                    now=now
                )

    def _create_ai_recommendation(
        self,
        segment: str,
        direction: str,
        strategy_name: str,
        probability: str,
        spot_price: float,
        now: datetime
    ) -> Optional[Dict[str, Any]]:
        """
        Constructs an AI Recommendation for Manual Mode, attaches recent bars for
        mini candle chart rendering, and dispatches a formatted Telegram alert.
        """
        seg_key = str(segment or "").strip().lower()
        if seg_key in ("nifty", "equity", "index"):
            seg_key = "index"
        elif seg_key in ("sensex", "bsesen", "bse"):
            seg_key = "sensex"
        elif seg_key in ("crude", "crudeoil", "mcx", "commodity"):
            seg_key = "commodity"
        elif seg_key in ("gold", "bullion"):
            seg_key = "gold"

        if hasattr(self, "active_trades") and (seg_key in self.active_trades or (seg_key in ("index", "sensex") and "equity" in self.active_trades)):
            logger.info(f"Skipping AI recommendation for {seg_key}: active trade already in progress")
            return None

        feed_adapter = None
        adapters_map = getattr(self, "broker_adapters", None)
        broker_sym = "SENSEX" if seg_key == "sensex" else ("NIFTY" if seg_key == "index" else ("CRUDEOIL" if seg_key == "commodity" else "GOLD"))
        if isinstance(adapters_map, dict) and adapters_map:
            from trading_engine.adapters.broker_router import get_feed_broker_for_symbol
            feed_adapter = adapters_map.get(get_feed_broker_for_symbol(broker_sym))
        if feed_adapter is None:
            feed_adapter = getattr(self, "broker_adapter", None)
        from trading_engine.adapters.broker_router import get_require_real_live_pricing
        strict_real = bool(feed_adapter and getattr(feed_adapter, "is_connected", False) and get_require_real_live_pricing())

        from trading_engine.quant_core.strategies.unified_ai_trader import UnifiedAITraderStrategy

        if seg_key == "index":
            eff_avail_equity = self.available_fno if self.available_fno > 0 else self.equity_available_capital
            self.equity_available_capital = eff_avail_equity
            plan = UnifiedAITraderStrategy.build_nifty_entry_plan(
                spot_price=spot_price,
                direction=direction,
                now=now,
                capital=self.equity_capital,
                available_capital=eff_avail_equity,
                risk_pct=self.risk_pct,
                sizing_mode=getattr(self, "sizing_mode", "compounding_7pct"),
                broker_adapter=feed_adapter,
                use_live_bus=True,
                require_real_data=strict_real,
                enable_smart_strike=False,
                allow_basket=getattr(self, "allow_basket", False),
            )
            symbol = "NIFTY"
            seg_display = "NSE Index"
            est_prem = float(plan.get("est_prem", 0.0))
            tgt_px = float(plan.get("target_px", 0.0))
            sl_px = float(plan.get("sl_px", 0.0))
            target_pts = round(max(0.0, tgt_px - est_prem), 2)
            sl_pts = round(max(0.0, est_prem - sl_px), 2)
            iv = 0.138
            theta = -9.2
            gamma = 0.0019
            target_underlying = round(spot_price + (45.0 if direction == "CALL" else -45.0), 2)
            sl_underlying = round(spot_price - (25.0 if direction == "CALL" else -25.0), 2)

        elif seg_key == "sensex":
            eff_avail_equity = self.available_fno if self.available_fno > 0 else self.equity_available_capital
            self.equity_available_capital = eff_avail_equity
            plan = UnifiedAITraderStrategy.build_sensex_entry_plan(
                spot_price=spot_price,
                direction=direction,
                now=now,
                available_margin=eff_avail_equity,
                broker_adapter=feed_adapter,
                require_real_data=strict_real,
            )
            symbol = "SENSEX"
            seg_display = "BSE SENSEX"
            est_prem = float(plan.get("est_prem", 0.0))
            tgt_px = float(plan.get("target_opt", 0.0))
            sl_px = float(plan.get("sl_opt", 0.0))
            target_pts = float(plan.get("target_opt_pts", 0.0))
            sl_pts = float(plan.get("sl_opt_pts", 0.0))
            iv = 0.145
            theta = -11.0
            gamma = 0.0015
            target_underlying = float(plan.get("target_underlying", spot_price))
            sl_underlying = float(plan.get("sl_underlying", spot_price))

        elif seg_key == "commodity":
            plan = self.strategy_evaluator.build_crude_entry_plan(
                spot_price=spot_price,
                direction=direction,
                now=now,
                capital=self.commodity_capital,
                available_capital=self.commodity_available_capital,
                risk_pct=self.risk_pct,
                broker_adapter=feed_adapter,
                use_live_bus=True,
                require_real_data=strict_real,
            )
            symbol = "CRUDEOIL"
            seg_display = "MCX Commodity"
            est_prem = float(plan.get("est_prem", 0.0))
            tgt_px = float(plan.get("target_opt", 0.0))
            sl_px = float(plan.get("sl_opt", 0.0))
            target_pts = float(plan.get("opt_tgt_pts", 0.0))
            sl_pts = float(plan.get("opt_sl_pts", 0.0))
            iv = 0.325
            theta = -12.5
            gamma = 0.0035
            target_underlying = float(plan.get("target_underlying", spot_price))
            sl_underlying = float(plan.get("sl_underlying", spot_price))

        else:  # gold
            plan = self.strategy_evaluator.build_gold_entry_plan(
                spot_price=spot_price,
                direction=direction,
                now=now,
                capital=self.gold_capital,
                available_capital=self.gold_available_capital,
                risk_pct=self.risk_pct,
                broker_adapter=feed_adapter,
                use_live_bus=True,
                require_real_data=strict_real,
            )
            symbol = "GOLD"
            seg_display = "MCX Bullion"
            est_prem = float(plan.get("est_prem", 0.0))
            tgt_px = float(plan.get("target_opt", 0.0))
            sl_px = float(plan.get("sl_opt", 0.0))
            target_pts = float(plan.get("target_opt_pts", 0.0))
            sl_pts = float(plan.get("sl_opt_pts", 0.0))
            iv = 0.175
            theta = -15.0
            gamma = 0.0008
            target_underlying = float(plan.get("target_underlying", spot_price))
            sl_underlying = float(plan.get("sl_underlying", spot_price))

        if not plan.get("allowed", False):
            logger.warning(f"❌ [AI RECOMMENDATION ABORTED] {plan.get('reason')} Required: ₹{plan.get('required_margin', 0):,.2f}")
            return None

        recent_bars = list(self.bar_history.get(symbol, []))[-20:]

        rec_id = f"REC_{seg_key.upper()}_{now.strftime('%Y%m%d_%H%M%S')}"
        rec = {
            "id": rec_id,
            "segment_key": seg_key,
            "segment": seg_display,
            "segment_display": seg_display,
            "symbol": symbol,
            "contract": plan.get("contract_symbol", ""),
            "canonical_symbol": plan.get("canonical_symbol", plan.get("contract_symbol", "")),
            "expiry_date": plan.get("expiry_date", ""),
            "pricing_source": plan.get("pricing_source", "AI_ESTIMATE"),
            "strike": plan.get("strike", 0.0),
            "option_type": plan.get("option_type", "CE"),
            "direction": direction,
            "trend": "BULLISH" if direction in ("CALL", "CE", "BUY_CE", "BULLISH") else "BEARISH",
            "strategy": strategy_name,
            "probability": probability,
            "spot_at_entry": spot_price,
            "current_spot": spot_price,
            "entry_rate": est_prem,
            "current_rate": est_prem,
            "initial_sl_price": sl_px,
            "target_price": tgt_px,
            "sl_price": sl_px,
            "target_pts": target_pts,
            "sl_pts": sl_pts,
            "target_underlying": target_underlying,
            "sl_underlying": sl_underlying,
            "tgt_u": plan.get("tgt_u", 0.0),
            "sl_u": plan.get("sl_u", 0.0),
            "trail_trig_u": plan.get("trail_trig_u", 0.0),
            "trail_lock_u": plan.get("trail_lock_u", 0.0),
            "opt_trail_pts": plan.get("opt_trail_pts", 0.0),
            "lots": plan.get("lots", 1),
            "units": plan.get("units", 50),
            "quantity": plan.get("units", 50),
            "required_margin": plan.get("required_margin", 0.0),
            "blocked_margin": plan.get("required_margin", 0.0),
            "strike_tier": plan.get("tier", "ATM"),
            "delta": float(plan.get("delta", 0.50)),
            "theta": theta,
            "gamma": gamma,
            "iv": iv,
            "volume": self.indices.get(symbol, {}).get("volume", 0),
            "buyer_strength": round(float(self.buyer_strength), 1),
            "seller_strength": round(float(self.seller_strength), 1),
            "is_disabled": False,
            "trap_reason": None,
            "created_at": now.isoformat(),
            "created_time": now.strftime("%H:%M:%S"),
            "recent_bars": recent_bars
        }

        self.recommendations[seg_key] = rec
        self.save_state()

        try:
            from trading_engine.adapters.telegram_notifier import default_telegram_notifier
            default_telegram_notifier.send_ai_trade_recommendation(rec)
        except Exception as e:
            logger.error(f"Error dispatching AI trade recommendation Telegram alert: {e}")

        logger.info(
            f"💡 [AI RECOMMENDATION GENERATED] {rec['contract']} ({rec['trend']}) @ ₹{rec['entry_rate']:.2f} | "
            f"Target: ₹{rec['target_price']:.2f} (+{target_pts} pts) | SL: ₹{rec['sl_price']:.2f} (-{sl_pts} pts) | "
            f"Margin: ₹{rec['required_margin']:,.2f} | Prob: {probability}"
        )
        return rec

    def _place_real_broker_order(
        self,
        action: str,
        trade_dict: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Executes genuine market order with broker API (ICICI Direct Breeze / Zerodha Kite).
        Translates canonical symbol into broker parameters and dispatches order.
        Returns: {"status": "success" | "error", "order_id": str, "message": str, "raw": Any}
        """
        symbol = trade_dict.get("symbol", "NIFTY")
        contract = trade_dict.get("contract", "") or trade_dict.get("canonical_symbol", "")
        strike = trade_dict.get("strike", 0)
        option_type = trade_dict.get("option_type", "CE")
        units = int(trade_dict.get("units", trade_dict.get("quantity", 0)))
        lots = int(trade_dict.get("lots", 1))
        from trading_engine.adapters.broker_router import get_trading_broker_for_symbol
        broker = str(trade_dict.get("trading_broker") or get_trading_broker_for_symbol(symbol)).lower()
        now_dt = datetime.now()

        logger.info(f"🚀 [REAL BROKER ORDER DISPATCH] Action={action} | Contract={contract} | Units={units} ({lots} lots) | Broker={broker}")

        if broker == "breeze":
            try:
                from trading_engine.adapters.breeze_adapter import default_breeze_adapter
                client = default_breeze_adapter.connect()
                if not client:
                    err_msg = "Breeze client connection failed or session token expired."
                    logger.error(f"❌ [BROKER ORDER REJECTED] {err_msg}")
                    return {"status": "error", "order_id": None, "message": err_msg}

                from trading_engine.adapters.symbol_translator import to_breeze_params
                expiry_iso = trade_dict.get("expiry_date")
                bparams = to_breeze_params(contract, exact_expiry_iso=expiry_iso)
                if not bparams:
                    bparams = to_breeze_params(symbol)

                if not bparams:
                    err_msg = f"Failed to translate contract {contract} into Breeze parameters."
                    logger.error(f"❌ [BROKER ORDER REJECTED] {err_msg}")
                    return {"status": "error", "order_id": None, "message": err_msg}

                stk_code = bparams.get("stock_code") or ("BSESEN" if "SENSEX" in symbol else ("CRUDE" if "CRUDE" in symbol else "NIFTY"))
                exch_code = bparams.get("exchange_code") or ("BFO" if "SENSEX" in symbol else ("MCX" if "CRUDE" in symbol else "NFO"))
                prod_type = bparams.get("product_type") or "options"
                right_str = bparams.get("right") or ("Call" if option_type == "CE" else "Put")
                strike_str = str(bparams.get("strike_price") or int(strike))
                expiry_str = bparams.get("expiry_date") or ""

                act_str = action.lower()
                validity_date_str = now_dt.strftime("%Y-%m-%d")

                self.api_calls_count += 1

                res = client.place_order(
                    stock_code=stk_code,
                    exchange_code=exch_code,
                    product=prod_type,
                    action=act_str,
                    order_type="market",
                    stoploss="",
                    quantity=str(units),
                    price="",
                    validity="day",
                    validity_date=validity_date_str,
                    disclosed_quantity="0",
                    expiry_date=expiry_str,
                    right=right_str,
                    strike_price=strike_str
                )

                logger.info(f"📡 [BREEZE PLACE_ORDER RESPONSE] {res}")

                if isinstance(res, dict) and res.get("Status") == 200 and res.get("Success"):
                    succ = res["Success"]
                    order_id = str(succ.get("order_id") or "")
                    msg = str(succ.get("message") or "Order placed successfully")
                    logger.info(f"✅ [REAL BROKER ORDER FILLED] OrderID: {order_id} | {msg}")

                    # Immediately query confirmed execution price from Breeze order book
                    exec_price = 0.0
                    for attempt in range(4):
                        try:
                            import time
                            time.sleep(0.3)
                            detail = client.get_order_detail(exchange_code=exch_code, order_id=order_id)
                            if isinstance(detail, dict) and detail.get("Success"):
                                order_recs = detail["Success"]
                                if isinstance(order_recs, list) and len(order_recs) > 0:
                                    rec = order_recs[0]
                                    avg_px = float(rec.get("average_price") or 0.0)
                                    status = str(rec.get("status", "")).strip().lower()
                                    if avg_px > 0:
                                        exec_price = avg_px
                                        logger.info(f"🎯 [BREEZE FILL RECONCILED] OrderID: {order_id} | Status: {status} | AvgPrice: ₹{exec_price:.2f}")
                                        break
                        except Exception as e:
                            logger.warning(f"Breeze fill reconcile attempt {attempt+1} error for {order_id}: {e}")

                    return {"status": "success", "order_id": order_id, "execution_price": exec_price, "message": msg, "raw": res}
                else:
                    err_text = ""
                    if isinstance(res, dict):
                        err_text = str(res.get("Error") or res.get("message") or res)
                    else:
                        err_text = str(res)
                    logger.error(f"❌ [REAL BROKER ORDER FAILED] Error: {err_text}")
                    return {"status": "error", "order_id": None, "message": err_text, "raw": res}

            except Exception as exc:
                logger.exception(f"❌ [REAL BROKER ORDER EXCEPTION] {exc}")
                return {"status": "error", "order_id": None, "message": str(exc)}

        elif broker == "kite":
            try:
                from trading_engine.adapters.kite_adapter import default_kite_adapter
                adapter = default_kite_adapter
                if not getattr(adapter, "is_connected", False):
                    adapter.connect()
                kite = getattr(adapter, "kite", None) or getattr(adapter, "client", None)
                if not kite:
                    return {"status": "error", "order_id": None, "message": "Kite client not connected"}

                from trading_engine.web.contract_data_manager import resolve_token_for_kite_symbol, _load_instruments
                tsym = contract.replace(" ", "")
                if "SENSEX" in symbol or "BANKEX" in symbol:
                    exch = "BFO"
                elif any(k in symbol.upper() for k in ("CRUDE", "GOLD", "NATGAS", "SILVER", "COPPER", "ZINC", "LEAD", "ALUMINIUM", "NICKEL")) or "MCX" in contract.upper():
                    exch = "MCX"
                else:
                    exch = "NFO"
                try:
                    tok, resolved_exch = resolve_token_for_kite_symbol(contract)
                    if tok:
                        for inst in _load_instruments():
                            if inst.get("instrument_token") == tok:
                                tsym = inst.get("tradingsymbol") or tsym
                                exch = inst.get("exchange") or resolved_exch or exch
                                break
                except Exception as ex_resolve:
                    logger.warning(f"Error resolving Kite tradingsymbol for {contract}: {ex_resolve}")

                ttype = kite.TRANSACTION_TYPE_BUY if action.upper() == "BUY" else kite.TRANSACTION_TYPE_SELL
                prod = kite.PRODUCT_NRML

                order_id = kite.place_order(
                    variety=kite.VARIETY_REGULAR,
                    exchange=exch,
                    tradingsymbol=tsym,
                    transaction_type=ttype,
                    quantity=units,
                    product=prod,
                    order_type=kite.ORDER_TYPE_MARKET
                )
                logger.info(f"✅ [KITE ORDER FILLED] OrderID: {order_id} | Tradingsymbol: {tsym} | Exch: {exch}")

                exec_price = 0.0
                for attempt in range(4):
                    try:
                        import time
                        time.sleep(0.3)
                        orders = kite.order_history(order_id)
                        if isinstance(orders, list) and len(orders) > 0:
                            last_order = orders[-1]
                            avg_px = float(last_order.get("average_price") or 0.0)
                            status = str(last_order.get("status", "")).strip().upper()
                            if avg_px > 0:
                                exec_price = avg_px
                                logger.info(f"🎯 [KITE FILL RECONCILED] OrderID: {order_id} | Status: {status} | AvgPrice: ₹{exec_price:.2f}")
                                break
                    except Exception as e:
                        logger.warning(f"Kite fill reconcile attempt {attempt+1} error for {order_id}: {e}")

                return {"status": "success", "order_id": str(order_id), "execution_price": exec_price, "message": "Kite order placed", "raw": order_id}

            except Exception as exc:
                logger.exception(f"❌ [KITE ORDER EXCEPTION] {exc}")
                return {"status": "error", "order_id": None, "message": str(exc)}

        else:
            return {"status": "error", "order_id": None, "message": f"Unsupported broker: {broker}"}

    def _subscribe_active_contract(self, contract: str):
        """Subscribes an active option contract to real-time tick feeds across connected brokers."""
        if not contract:
            return
        try:
            from trading_engine.web.contract_data_manager import pin_trade_symbol
            pin_trade_symbol(contract)
        except Exception:
            pass

        # 1. Breeze WebSocket feed
        try:
            from trading_engine.adapters.breeze_adapter import default_breeze_adapter
            if getattr(default_breeze_adapter, "ws_connected", False):
                default_breeze_adapter.subscribe_feeds(contract)
                logger.info(f"📡 [LIVE FEED] Subscribed option contract {contract} on Breeze WebSocket.")
        except Exception as e:
            logger.warning(f"Failed to subscribe {contract} on Breeze: {e}")

        # 2. Kite WebSocket feed (ultra-fast sub-second option ticks)
        try:
            from trading_engine.adapters.kite_adapter import default_kite_adapter
            if getattr(default_kite_adapter, "ws_connected", False):
                default_kite_adapter.subscribe_feeds(contract)
                logger.info(f"📡 [LIVE FEED] Subscribed option contract {contract} on Kite WebSocket.")
        except Exception as e:
            logger.warning(f"Failed to subscribe {contract} on Kite: {e}")

    def _unsubscribe_closed_contract(self, contract: str):
        """Unsubscribes closed option contract from tick feeds."""
        if not contract:
            return
        try:
            from trading_engine.web.contract_data_manager import unpin_trade_symbol
            unpin_trade_symbol(contract)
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

    def _open_live_trade(
        self,
        direction: str,
        strategy_name: str,
        probability: str,
        spot_price: float,
        now: datetime
    ):
        """Constructs Dynamic Option contract via SmartStrikeOptimizer and opens a genuine Live trade."""
        feed_adapter = None
        adapters_map = getattr(self, "broker_adapters", None)
        if isinstance(adapters_map, dict) and adapters_map:
            from trading_engine.adapters.broker_router import get_feed_broker_for_symbol
            feed_adapter = adapters_map.get(get_feed_broker_for_symbol("NIFTY"))
        if feed_adapter is None:
            feed_adapter = getattr(self, "broker_adapter", None)
        # In Live Trading, strictly enforce real live broker tick data
        strict_real = True

        from trading_engine.quant_core.strategies.unified_ai_trader import UnifiedAITraderStrategy
        eff_avail_equity = self.available_fno if self.available_fno > 0 else self.equity_available_capital
        self.equity_available_capital = eff_avail_equity
        nifty_bars_hist = self.bar_history.get("NIFTY") or self.bar_history.get("NIFTY 50") or []
        plan = UnifiedAITraderStrategy.build_nifty_entry_plan(
            spot_price=spot_price,
            direction=direction,
            now=now,
            capital=self.equity_capital,
            available_capital=eff_avail_equity,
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
                f"❌ [LIVE TRADE ABORTED] {plan['reason']} "
                f"Required: ₹{plan['required_margin']:,.2f}, Available: ₹{self.equity_available_capital:,.2f}"
            )
            return

        pricing_source = plan["pricing_source"]
        if pricing_source not in REAL_DATA_PRICING_SOURCES:
            logger.warning(
                f"❌ [LIVE TRADE ABORTED] Real market quote unavailable ({pricing_source}). Synthetic fallback prohibited in Live Trading."
            )
            return

        # Deduct / block margin immediately upon trade decision
        self.equity_blocked_capital = plan["required_margin"]
        self.equity_available_capital = round(self.equity_capital - self.equity_blocked_capital, 2)

        from trading_engine.core.trading_rules import apply_entry_slippage_to_plan
        est_prem, target_px, sl_px = apply_entry_slippage_to_plan(
            "NIFTY", plan["est_prem"], plan["target_px"], plan["sl_px"], "LIVE"
        )
        lots = plan["lots"]
        units = plan["units"]
        contract_sym = plan["contract_symbol"]
        opt_type = plan["option_type"]

        from trading_engine.adapters.broker_router import get_trading_broker_for_symbol
        exec_broker = get_trading_broker_for_symbol("NIFTY")
        trade_id = f"LTR_{now.strftime('%Y%m%d_%H%M%S')}"
        trade_obj = {
            "id": trade_id,
            "trade_id": trade_id,
            "trading_broker": exec_broker,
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
            "execution_mode": self.execution_mode,
            "broker_status": "PENDING"
        }

        if self.execution_mode == "LIVE":
            order_res = self._place_real_broker_order("BUY", trade_obj)
            if order_res.get("status") != "success":
                # Rollback blocked capital
                self.equity_blocked_capital = 0.0
                self.equity_available_capital = self.equity_capital
                logger.error(
                    f"❌ [LIVE TRADE REJECTED BY BROKER] {order_res.get('message')} - Capital unblocked."
                )
                return
            trade_obj["broker_status"] = "FILLED"
            trade_obj["broker_order_id"] = order_res.get("order_id")
            actual_fill = float(order_res.get("execution_price") or 0.0)
            if actual_fill > 0:
                trade_obj["entry_price"] = actual_fill
                trade_obj["entry_rate"] = actual_fill
                trade_obj["current_price"] = actual_fill
                tgt_pts = plan["target_px"] - plan["est_prem"]
                sl_pts = plan["est_prem"] - plan["sl_px"]
                trade_obj["target"] = round(actual_fill + tgt_pts, 2)
                trade_obj["sl"] = round(max(1.0, actual_fill - sl_pts), 2)
                trade_obj["stop_loss"] = trade_obj["sl"]
                actual_margin = round(actual_fill * units, 2)
                trade_obj["blocked_margin"] = actual_margin
                self.equity_blocked_capital = actual_margin
                self.equity_available_capital = round(self.equity_capital - self.equity_blocked_capital, 2)
                logger.info(
                    f"🎯 [LIVE NIFTY RE-ANCHORED TO REAL BROKER FILL] Entry: ₹{actual_fill:.2f} | "
                    f"TGT: ₹{trade_obj['target']} | SL: ₹{trade_obj['sl']} | Blocked: ₹{actual_margin:,.2f}"
                )
        else:
            trade_obj["broker_status"] = "MOCKED_FILLED"

        self.active_trade = trade_obj
        if not hasattr(self, "active_trades"):
            self.active_trades = {}
        self.active_trades["equity"] = trade_obj

        # Subscribe to real option ticks across connected brokers
        self._subscribe_active_contract(contract_sym)

        logger.info(
            f"🚨 [LIVE TRADE OPENED - {self.execution_mode}] {contract_sym} ({trade_obj['trend']}) "
            f"@ ₹{est_prem:.2f} [{pricing_source}] | Lots: {lots} ({units} units) | Blocked Margin: ₹{plan['required_margin']:,.2f} | "
            f"Free Equity Capital: ₹{self.equity_available_capital:,.2f} | TGT: ₹{target_px} | SL: ₹{sl_px}"
        )
        self.save_state()

    def _open_sensex_live_trade(
        self,
        direction: str,
        strategy_name: str,
        probability: str,
        spot_price: float,
        now: datetime
    ):
        """Constructs Dynamic BSE SENSEX ATM Option contract and opens a genuine Live trade."""
        feed_adapter = None
        adapters_map = getattr(self, "broker_adapters", None)
        if isinstance(adapters_map, dict) and adapters_map:
            from trading_engine.adapters.broker_router import get_feed_broker_for_symbol
            feed_adapter = adapters_map.get(get_feed_broker_for_symbol("SENSEX"))
        if feed_adapter is None:
            feed_adapter = getattr(self, "broker_adapter", None)

        eff_avail_equity = self.available_fno if self.available_fno > 0 else self.equity_available_capital
        self.equity_available_capital = eff_avail_equity

        # Enforce strict real broker quote and correct lot size (20)
        plan = UnifiedAITraderStrategy.build_sensex_entry_plan(
            spot_price=spot_price,
            direction=direction,
            now=now,
            available_margin=eff_avail_equity,
            broker_adapter=feed_adapter,
            require_real_data=True,
            use_live_bus=True,
            risk_pct=self.risk_pct,
        )

        if not plan["allowed"]:
            logger.warning(
                f"❌ [LIVE SENSEX TRADE ABORTED] {plan['reason']} "
                f"Required: ₹{plan['required_margin']:,.2f}, Available: ₹{self.equity_available_capital:,.2f}"
            )
            return

        pricing_source = plan["pricing_source"]
        if pricing_source not in REAL_DATA_PRICING_SOURCES:
            logger.warning(
                f"❌ [LIVE SENSEX TRADE ABORTED] Real market quote unavailable ({pricing_source}). Synthetic fallback prohibited in Live Trading."
            )
            return

        # Deduct / block margin immediately upon trade decision
        self.equity_blocked_capital = plan["required_margin"]
        self.equity_available_capital = round(self.equity_capital - self.equity_blocked_capital, 2)

        from trading_engine.core.trading_rules import apply_entry_slippage_to_plan
        est_prem, target_px, sl_px = apply_entry_slippage_to_plan(
            "SENSEX", plan["est_prem"], plan["target_opt"], plan["sl_opt"], "LIVE"
        )
        lots = plan["lots"]
        units = plan["units"]
        contract_sym = plan["contract_symbol"]
        opt_type = plan["option_type"]

        from trading_engine.adapters.broker_router import get_trading_broker_for_symbol
        exec_broker = get_trading_broker_for_symbol("SENSEX")
        trade_id = f"LTR_BSX_{now.strftime('%Y%m%d_%H%M%S')}"
        trade_obj = {
            "id": trade_id,
            "trade_id": trade_id,
            "trading_broker": exec_broker,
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
            "execution_mode": self.execution_mode,
            "broker_status": "PENDING",
            "has_live_option_tick": True
        }

        if self.execution_mode == "LIVE":
            order_res = self._place_real_broker_order("BUY", trade_obj)
            if order_res.get("status") != "success":
                self.equity_blocked_capital = 0.0
                self.equity_available_capital = self.equity_capital
                logger.error(
                    f"❌ [LIVE SENSEX TRADE REJECTED BY BROKER] {order_res.get('message')} - Capital unblocked."
                )
                return
            trade_obj["broker_status"] = "FILLED"
            trade_obj["broker_order_id"] = order_res.get("order_id")
            actual_fill = float(order_res.get("execution_price") or 0.0)
            if actual_fill > 0:
                trade_obj["entry_price"] = actual_fill
                trade_obj["entry_rate"] = actual_fill
                trade_obj["current_price"] = actual_fill
                tgt_pts = plan["target_opt_pts"]
                sl_pts = plan["sl_opt_pts"]
                trade_obj["target"] = round(actual_fill + tgt_pts, 2)
                trade_obj["sl"] = round(max(1.0, actual_fill - sl_pts), 2)
                trade_obj["stop_loss"] = trade_obj["sl"]
                actual_margin = round(actual_fill * units, 2)
                trade_obj["blocked_margin"] = actual_margin
                self.equity_blocked_capital = actual_margin
                self.equity_available_capital = round(self.equity_capital - self.equity_blocked_capital, 2)
                logger.info(
                    f"🎯 [LIVE SENSEX RE-ANCHORED TO REAL BROKER FILL] Entry: ₹{actual_fill:.2f} | "
                    f"TGT: ₹{trade_obj['target']} | SL: ₹{trade_obj['sl']} | Blocked: ₹{actual_margin:,.2f}"
                )
        else:
            trade_obj["broker_status"] = "MOCKED_FILLED"

        self.active_trade = trade_obj
        if not hasattr(self, "active_trades"):
            self.active_trades = {}
        self.active_trades["sensex"] = trade_obj

        # Subscribe to real option ticks across connected brokers
        self._subscribe_active_contract(contract_sym)

        logger.info(
            f"🚨 [LIVE SENSEX TRADE OPENED - {self.execution_mode}] {contract_sym} ({trade_obj['trend']}) "
            f"@ ₹{est_prem:.2f} [{pricing_source}] | Lots: {lots} ({units} units) | Blocked Margin: ₹{plan['required_margin']:,.2f} | "
            f"Free Index Capital: ₹{self.equity_available_capital:,.2f} | TGT: ₹{target_px} | SL: ₹{sl_px}"
        )
        self.save_state()

    def _execute_commodity_live_entry(
        self,
        symbol: str,
        direction: str,
        strategy_name: str,
        probability: str,
        current_price: float,
        now: datetime
    ):
        """Constructs Dynamic CRUDE Option contract via shared SSOT entry plan."""
        feed_adapter = None
        adapters_map = getattr(self, "broker_adapters", None)
        if isinstance(adapters_map, dict) and adapters_map:
            from trading_engine.adapters.broker_router import get_feed_broker_for_symbol
            feed_adapter = adapters_map.get(get_feed_broker_for_symbol("CRUDEOIL"))
        if feed_adapter is None:
            feed_adapter = getattr(self, "broker_adapter", None)
        strict_real = True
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
                f"❌ [COMMODITY LIVE TRADE ABORTED] {plan['reason']} "
                f"Required: ₹{plan['required_margin']:,.2f}, Available: ₹{self.commodity_available_capital:,.2f}"
            )
            return

        pricing_source = plan["pricing_source"]
        if pricing_source not in REAL_DATA_PRICING_SOURCES:
            logger.warning(
                f"❌ [COMMODITY LIVE TRADE ABORTED] Real market quote unavailable ({pricing_source}). Synthetic fallback prohibited in Live Trading."
            )
            return

        self.commodity_blocked_capital = plan["required_margin"]
        self.commodity_available_capital = round(self.commodity_capital - self.commodity_blocked_capital, 2)

        contract_sym = plan["contract_symbol"]
        est_prem = plan["est_prem"]
        target_px = plan["target_underlying"]
        sl_px = plan["sl_underlying"]
        trend_str = "BULLISH" if direction == "CALL" else "BEARISH"
        lots = plan["lots"]
        units = plan["units"]
        required_margin = plan["required_margin"]

        if any(k in str(symbol or "").upper() for k in ("GOLD", "SILVER")) and not getattr(self, "gold_trading_enabled", False):
            logger.info(f"⛔ [GOLD TRADING DISABLED] Skipping live entry for {symbol} (No trading on Gold).")
            return
        from trading_engine.adapters.broker_router import get_trading_broker_for_symbol
        exec_broker = get_trading_broker_for_symbol(symbol)
        trade_id = f"LTR_MCX_{now.strftime('%Y%m%d_%H%M%S')}"
        trade_obj = {
            "id": trade_id,
            "trade_id": trade_id,
            "trading_broker": exec_broker,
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
            "segment": "MCX Commodity",
            "execution_mode": self.execution_mode,
            "broker_status": "PENDING"
        }

        if self.execution_mode == "LIVE":
            order_res = self._place_real_broker_order("BUY", trade_obj)
            if order_res.get("status") != "success":
                self.commodity_blocked_capital = 0.0
                self.commodity_available_capital = self.commodity_capital
                logger.error(
                    f"❌ [COMMODITY LIVE TRADE REJECTED BY BROKER] {order_res.get('message')} - Capital unblocked."
                )
                return
            trade_obj["broker_status"] = "FILLED"
            trade_obj["broker_order_id"] = order_res.get("order_id")
            actual_fill = float(order_res.get("execution_price") or 0.0)
            if actual_fill > 0:
                trade_obj["entry_price"] = actual_fill
                trade_obj["entry_rate"] = actual_fill
                trade_obj["current_price"] = actual_fill
                tgt_pts = plan.get("target_opt_pts", 20.0)
                sl_pts = plan.get("sl_opt_pts", 12.0)
                trade_obj["target"] = round(actual_fill + tgt_pts, 2)
                trade_obj["sl"] = round(max(1.0, actual_fill - sl_pts), 2)
                trade_obj["stop_loss"] = trade_obj["sl"]
                actual_margin = round(actual_fill * units, 2)
                trade_obj["blocked_margin"] = actual_margin
                self.commodity_blocked_capital = actual_margin
                self.commodity_available_capital = round(self.commodity_capital - self.commodity_blocked_capital, 2)
                logger.info(
                    f"🎯 [COMMODITY LIVE RE-ANCHORED TO REAL BROKER FILL] Entry: ₹{actual_fill:.2f} | "
                    f"TGT: ₹{trade_obj['target']} | SL: ₹{trade_obj['sl']} | Blocked: ₹{actual_margin:,.2f}"
                )
        else:
            trade_obj["broker_status"] = "MOCKED_FILLED"

        self.active_trade = trade_obj
        if not hasattr(self, "active_trades"):
            self.active_trades = {}
        self.active_trades["commodity"] = trade_obj

        # Subscribe to real option ticks across connected brokers
        self._subscribe_active_contract(contract_sym)
        self.save_state()
        logger.info(
            f"🚨 [LIVE TRADE OPENED - {self.execution_mode}] {contract_sym} ({trend_str}) @ ₹{est_prem:.2f} | "
            f"Lots: {lots} ({units} units) | Blocked Margin: ₹{required_margin:,.2f} | "
            f"Free Crude Capital: ₹{self.commodity_available_capital:,.2f}"
        )

    def _execute_gold_live_entry(
        self,
        symbol: str,
        direction: str,
        strategy_name: str,
        probability: str,
        current_price: float,
        now: datetime
    ):
        """Constructs Dynamic MCX Gold Option contract via shared SSOT entry plan and executes live order."""
        if not getattr(self, "gold_trading_enabled", False):
            logger.info(f"⛔ [GOLD TRADING DISABLED] Skipping live entry for {symbol}.")
            return

        feed_adapter = None
        adapters_map = getattr(self, "broker_adapters", None)
        if isinstance(adapters_map, dict) and adapters_map:
            from trading_engine.adapters.broker_router import get_feed_broker_for_symbol
            feed_adapter = adapters_map.get(get_feed_broker_for_symbol("GOLD"))
        if feed_adapter is None:
            feed_adapter = getattr(self, "broker_adapter", None)

        strict_real = True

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
                f"❌ [GOLD LIVE TRADE ABORTED] {plan['reason']} "
                f"Required Margin: ₹{plan['required_margin']:,.2f}, Available: ₹{self.gold_available_capital:,.2f}"
            )
            return

        pricing_source = plan["pricing_source"]
        if pricing_source not in REAL_DATA_PRICING_SOURCES:
            logger.warning(
                f"❌ [GOLD LIVE TRADE ABORTED] Real market quote unavailable ({pricing_source}). Synthetic fallback prohibited in Live Trading."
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

        from trading_engine.adapters.broker_router import get_trading_broker_for_symbol
        exec_broker = get_trading_broker_for_symbol(symbol)
        trade_id = f"LTR_GOLD_{now.strftime('%Y%m%d_%H%M%S')}"
        trade_obj = {
            "id": trade_id,
            "trade_id": trade_id,
            "trading_broker": exec_broker,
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
            "target_opt_pts": plan.get("target_opt_pts", 0.0),
            "sl_opt_pts": plan.get("sl_opt_pts", 0.0),
            "trail_trig_u": plan["trail_trig_u"],
            "trail_lock_u": plan["trail_lock_u"],
            "trail_active": False,
            "opt_tgt_pts": plan.get("target_opt_pts", 0.0),
            "opt_sl_pts": plan.get("sl_opt_pts", 0.0),
            "opt_trail_pts": plan.get("opt_trail_pts", 0.0),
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
            "segment": "MCX Bullion",
            "execution_mode": self.execution_mode,
            "broker_status": "PENDING"
        }

        if self.execution_mode == "LIVE":
            order_res = self._place_real_broker_order("BUY", trade_obj)
            if order_res.get("status") != "success":
                self.gold_blocked_capital = 0.0
                self.gold_available_capital = self.gold_capital
                logger.error(
                    f"❌ [GOLD LIVE TRADE REJECTED BY BROKER] {order_res.get('message')} - Capital unblocked."
                )
                return
            trade_obj["broker_status"] = "FILLED"
            trade_obj["broker_order_id"] = order_res.get("order_id")
            actual_fill = float(order_res.get("execution_price") or 0.0)
            if actual_fill > 0:
                trade_obj["entry_price"] = actual_fill
                trade_obj["entry_rate"] = actual_fill
                trade_obj["current_price"] = actual_fill
                tgt_pts = plan["target_opt_pts"]
                sl_pts = plan["sl_opt_pts"]
                trade_obj["target"] = round(actual_fill + tgt_pts, 2)
                trade_obj["sl"] = round(max(1.0, actual_fill - sl_pts), 2)
                trade_obj["stop_loss"] = trade_obj["sl"]
                actual_margin = round(actual_fill * units, 2)
                trade_obj["blocked_margin"] = actual_margin
                self.gold_blocked_capital = actual_margin
                self.gold_available_capital = round(self.gold_capital - self.gold_blocked_capital, 2)
                logger.info(
                    f"🎯 [GOLD LIVE RE-ANCHORED TO REAL BROKER FILL] Entry: ₹{actual_fill:.2f} | "
                    f"TGT: ₹{trade_obj['target']} | SL: ₹{trade_obj['sl']} | Blocked: ₹{actual_margin:,.2f}"
                )
        else:
            trade_obj["broker_status"] = "MOCKED_FILLED"

        if not hasattr(self, "active_trades"):
            self.active_trades = {}
        self.active_trades["gold"] = trade_obj
        self._active_trade = trade_obj

        # Subscribe to real option ticks across connected brokers
        self._subscribe_active_contract(contract_sym)
        self.save_state()

        try:
            from trading_engine.adapters.telegram_notifier import default_telegram_notifier
            default_telegram_notifier.send_live_trade_entered(trade_obj)
        except Exception as e:
            logger.error(f"Error sending live gold trade entered notification: {e}")

        logger.info(
            f"🚨 [GOLD LIVE TRADE OPENED - {self.execution_mode}] {contract_sym} ({trend_str}) @ ₹{est_prem:.2f} | "
            f"Lots: {lots} ({units} units) | Blocked Margin: ₹{required_margin:,.2f} | "
            f"Free Gold Capital: ₹{self.gold_available_capital:,.2f} | TGT: ₹{plan['target_opt']} | SL: ₹{plan['sl_opt']}"
        )

    def _close_active_trade(
        self,
        reason: str,
        exit_price: float,
        exit_time: datetime,
        opt_pts: Optional[float] = None,
        trade_to_close: Optional[Dict[str, Any]] = None
    ):
        """Finalizes active trade, unblocks margin, and settles P&L."""
        if trade_to_close is None:
            trade_to_close = self.active_trade
        if not trade_to_close:
            return

        pos = trade_to_close
        seg_key = self._trade_segment_key(pos)
        is_gold = (seg_key == "gold")
        is_comm = (seg_key == "commodity") or is_gold

        # 1. Real broker order dispatch on square-off / exit FIRST in LIVE mode
        broker_exit_id = None
        broker_exit_status = "MOCKED_FILLED"
        broker_exit_error = None
        actual_exit_price = exit_price

        if pos.get("execution_mode") == "LIVE" and pos.get("broker_status") == "FILLED":
            sell_res = self._place_real_broker_order("SELL", pos)
            if sell_res.get("status") == "success":
                broker_exit_id = sell_res.get("order_id")
                broker_exit_status = "FILLED"
                fill_px = float(sell_res.get("execution_price") or 0.0)
                if fill_px > 0:
                    actual_exit_price = fill_px
                    logger.info(f"🎯 [REAL BROKER EXIT ORDER CONFIRMED] OrderID: {broker_exit_id} @ ₹{actual_exit_price:.2f}")
                else:
                    logger.info(f"✅ [REAL BROKER EXIT ORDER FILLED] OrderID: {broker_exit_id}")
            else:
                broker_exit_status = "FAILED"
                broker_exit_error = sell_res.get("message")
                logger.critical(
                    f"⚠️ [REAL BROKER EXIT ORDER FAILED] Error: {sell_res.get('message')} | Immediate manual broker intervention advised!"
                )

        exit_price = actual_exit_price

        # Unsubscribe option contract feeds across connected brokers
        self._unsubscribe_closed_contract(pos.get("contract"))

        is_option = (
            pos.get("option_type") in ("CE", "PE")
            or str(pos.get("action", "")).startswith("BUY")
            or " PE" in str(pos.get("contract", ""))
            or " CE" in str(pos.get("contract", ""))
        )

        if opt_pts is not None and pos.get("execution_mode") != "LIVE":
            pts = round(opt_pts, 2)
        elif not is_option and pos.get("trend") in ("BEARISH", "SHORT", "PUT") and is_comm:
            pts = round(pos["entry_price"] - exit_price, 2)
        else:
            pts = round(exit_price - pos["entry_price"], 2)

        gross = round(pts * pos["units"], 2)
        charges = self.strategy_evaluator.calculate_charges(pos["lots"], pos["units"], is_commodity=is_comm)
        net = round(gross - charges, 2)
        invested = pos["entry_price"] * pos["units"]
        roi = round((net / invested) * 100.0, 2) if invested > 0 else 0.0

        closed_rec = {
            "id": pos.get("id", f"LTR_{exit_time.strftime('%Y%m%d_%H%M%S')}"),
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
            "charges": charges,
            "net": net,
            "roi": roi,
            "lots": pos.get("lots", 1),
            "units": pos.get("units", pos.get("quantity", 50)),
            "quantity": pos.get("units", pos.get("quantity", 50)),
            "blocked_margin": pos.get("blocked_margin", 0.0),
            "segment": pos.get("segment", "NSE Cash" if not is_comm else "MCX Commodity"),
            "execution_mode": pos.get("execution_mode", self.execution_mode),
            "broker_exit_order_id": broker_exit_id,
            "broker_exit_status": broker_exit_status,
        }
        if broker_exit_error:
            closed_rec["broker_exit_error"] = broker_exit_error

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
            logger.info(f"Updated existing closed trade record {target_id}")
        else:
            self.trade_history.append(closed_rec)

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
                if v is pos
                or (target_id and (v.get("id") == target_id or v.get("trade_id") == target_id))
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
        logger.info(
            f"✅ [LIVE TRADE CLOSED - {closed_rec['execution_mode']}] {closed_rec['contract']} | "
            f"Net PnL: {net:+,.2f} ({pts:+.2f} pts) | Reason: {reason} | {acc_name}: ₹{acc_cap:,.2f} | Total Capital: ₹{self.capital:,.2f}"
        )

    def force_exit_active_trade(self, trade_id: Optional[str] = None) -> Dict[str, Any]:
        """Manually forces market exit for targeted active position."""
        if not hasattr(self, "active_trades") or not self.active_trades:
            if not self.active_trade:
                return {"status": "error", "message": "No active live trade to exit"}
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
            return {"status": "error", "message": "No matching active live trade to exit"}

        now = datetime.now()
        exit_px = target_trade.get("current_price", target_trade.get("entry_price", 0.0))
        self._close_active_trade(reason="Manual Force Market Exit", exit_price=exit_px, exit_time=now, trade_to_close=target_trade)
        return {"status": "success", "message": f"Active position ({target_trade.get('contract', '')}) forcefully squared off at market"}

    def get_today_trade_counts(self, today_str: Optional[str] = None) -> Tuple[int, int, int]:
        """Returns (index_trades_count, commodity_trades_count, total_trades_count) for today."""
        if not today_str:
            today_str = datetime.now().strftime("%Y-%m-%d")
        today_trades = [t for t in self.trade_history if t.get("date") == today_str]
        comm_cnt = sum(1 for t in today_trades if self._is_commodity_trade(t))
        idx_cnt = len(today_trades) - comm_cnt
        return idx_cnt, comm_cnt, len(today_trades)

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
        logger.info(f"⚡ [LIVE PAUSE RESET] Manual pause reset applied for segment='{segment}' at {now_iso}")
        return res

    def check_index_dynamic_trade_allowed(
        self,
        now: Optional[datetime] = None,
        today_str: Optional[str] = None
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """
        Evaluates dynamic index (NSE Equity / Options) trade rules independently from Commodity:
        1. If the day is profitable (today index net P&L > 0) -> Unlimited index trades allowed.
        2. If 2 or more trades consecutively result in loss -> Take lockdown pause (configurable: index_pause_hours), then try again.
        3. If 3rd trade (or index_loss_streak_stop) also results in loss -> Stop index trading for the day.
        4. Completely independent from MCX commodity trades and loss streaks.
        """
        if now is None:
            now = datetime.now()
        if today_str is None:
            today_str = now.strftime("%Y-%m-%d")

        today_trades = [t for t in self.trade_history if t.get("date") == today_str]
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
            gold_cnt = len([t for t in self.trade_history if t.get("date") == today_str and self._is_gold_trade(t)])
            max_g = getattr(self, "max_trades_gold", 0)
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

    def sync_broker_data(self, force: bool = False) -> Dict[str, Any]:
        """
        Synchronizes live broker account data directly from ICICI Direct Breeze API:
        1. Real F&O Funds, Margins, and Bank Balances
        2. Real Portfolio Positions
        3. Real Executed Trade Book for today
        4. Real Market Index Quotes (NIFTY, BANK NIFTY, SENSEX)
        Uses a 15-second cache to avoid hitting Breeze rate limits unless force=True.
        """
        import time
        now = time.time()
        # Cooldown guard (15s cache TTL)
        if not force and (now - self._last_sync_timestamp < 15.0):
            return {
                "status": "cached",
                "broker_name": self.broker_name,
                "bank_account": self.bank_account,
                "allocated_fno": self.allocated_fno,
                "blocked_fno": self.blocked_fno,
                "available_fno": self.available_fno,
                "allocated_commodity": self.allocated_commodity,
                "blocked_commodity": self.blocked_commodity,
                "available_commodity": self.available_commodity,
                "unallocated_balance": self.unallocated_balance,
                "total_liquid_funds": self.total_liquid_funds,
                "trades_count": len(self.trade_history),
                "last_broker_sync": self.last_broker_sync,
                "api_calls_count": self.api_calls_count,
                "api_quota_limit": self.api_quota_limit,
                "api_quota_remaining": max(0, self.api_quota_limit - self.api_calls_count),
            }

        try:
            from trading_engine.adapters.broker_router import (
                get_trading_broker_for_group,
                get_feed_broker_for_group,
            )
            from trading_engine.adapters.breeze_adapter import default_breeze_adapter
            from trading_engine.adapters.kite_adapter import default_kite_adapter

            idx_trading_broker = get_trading_broker_for_group("index")
            mcx_trading_broker = get_trading_broker_for_group("mcx")
            gold_trading_broker = get_trading_broker_for_group("gold")

            breeze_client = None
            needs_breeze = (
                idx_trading_broker == "breeze"
                or mcx_trading_broker == "breeze"
                or gold_trading_broker == "breeze"
                or get_feed_broker_for_group("index") == "breeze"
            )
            if needs_breeze:
                try:
                    breeze_client = default_breeze_adapter.connect()
                except Exception as eb_c:
                    logger.warning(f"Breeze client connect failed: {eb_c}")

            kite_client = None
            needs_kite = (
                idx_trading_broker == "kite"
                or mcx_trading_broker == "kite"
                or gold_trading_broker == "kite"
                or default_kite_adapter.is_configured()
            )
            if needs_kite:
                try:
                    kite_client = default_kite_adapter.connect()
                except Exception as ek_c:
                    logger.warning(f"Kite client connect failed: {ek_c}")

            if not breeze_client and not kite_client:
                logger.warning("Neither Breeze nor Kite client connection succeeded during sync_broker_data.")
                return {"status": "error", "message": "Failed to connect to configured broker APIs"}

            self._last_sync_timestamp = now
            self.broker_connected = True
            client = breeze_client

            # Track Breeze API daily rate limit quota (4 calls per manual sync: funds, positions, orders, trades)
            if breeze_client:
                today_str = datetime.now().strftime("%Y-%m-%d")
                if self.api_calls_date != today_str:
                    self.api_calls_date = today_str
                    self.api_calls_count = 0
                self.api_calls_count += 4
                logger.info(f"📡 [BREEZE REST QUOTA] Explicit broker sync invoked. API Calls Today: {self.api_calls_count} / {self.api_quota_limit}")

            # 1a. Fetch Real Funds from ICICI Direct Breeze
            if breeze_client:
                try:
                    funds_res = breeze_client.get_funds()
                    if isinstance(funds_res, dict) and "Success" in funds_res and isinstance(funds_res["Success"], dict):
                        fdata = funds_res["Success"]
                        self.bank_account = str(fdata.get("bank_account") or self.bank_account)

                        if idx_trading_broker == "breeze":
                            self.allocated_fno = float(fdata.get("allocated_fno", 0.0) or 0.0)
                            self.blocked_fno = float(fdata.get("block_by_trade_fno", 0.0) or 0.0)
                            self.available_fno = max(0.0, self.allocated_fno - self.blocked_fno)
                            self.equity_capital = self.allocated_fno
                            self.equity_blocked_capital = self.blocked_fno
                            self.equity_available_capital = self.available_fno
                            self.equity_initial_capital = self.allocated_fno

                        # ONLY set commodity capital from Breeze if MCX is configured for Breeze!
                        if mcx_trading_broker == "breeze":
                            self.allocated_commodity = float(fdata.get("allocated_commodity", 0.0) or 0.0)
                            self.blocked_commodity = float(fdata.get("block_by_trade_commodity", 0.0) or 0.0)
                            self.available_commodity = max(0.0, self.allocated_commodity - self.blocked_commodity)
                            self.commodity_capital = self.allocated_commodity
                            self.commodity_blocked_capital = self.blocked_commodity
                            self.commodity_available_capital = self.available_commodity
                            self.commodity_initial_capital = self.allocated_commodity

                        self.unallocated_balance = float(fdata.get("unallocated_balance", 0.0) or 0.0)
                except Exception as e:
                    logger.error(f"Error fetching Breeze funds: {e}")

            # 2. Fetch Real Trade Book across exchanges so we can correlate orders & positions
            orders = []
            trades = []
            order_time_map = {}
            pending_sl_map = {}
            buy_orders_map = {}  # key: (strike, right) -> buy order details
            if breeze_client:
                try:
                    today_iso = datetime.now().strftime("%Y-%m-%dT06:00:00.000Z")
                    today_end = datetime.now().strftime("%Y-%m-%dT23:59:59.000Z")

                    exch_list = ["NFO", "BFO"]
                    if mcx_trading_broker == "breeze":
                        exch_list.append("MCX")

                    for exch in exch_list:
                        try:
                            orders_res = breeze_client.get_order_list(exchange_code=exch, from_date=today_iso, to_date=today_end)
                            raw_o = orders_res.get("Success", []) if isinstance(orders_res, dict) and isinstance(orders_res.get("Success"), list) else []
                            orders.extend(raw_o)
                        except Exception as eo:
                            logger.debug(f"Breeze get_order_list for {exch} skipped/failed: {eo}")

                        try:
                            trades_res = breeze_client.get_trade_list(exchange_code=exch, from_date=today_iso, to_date=today_end)
                            raw_t = trades_res.get("Success", []) if isinstance(trades_res, dict) and isinstance(trades_res.get("Success"), list) else []
                            trades.extend(raw_t)
                        except Exception as et:
                            logger.debug(f"Breeze get_trade_list for {exch} skipped/failed: {et}")

                    for o in orders:
                        if not isinstance(o, dict):
                            continue
                        oid = o.get("order_id")
                        if oid:
                            order_time_map[oid] = o.get("order_datetime") or ""
                        # Record pending GTT / Stop Loss orders & executed Buy entries
                        stk_val = str(o.get("strike_price") or "").replace(".0", "")
                        rt_val = str(o.get("right") or "").upper()
                        act_val = str(o.get("action") or "").upper()
                        status_val = str(o.get("status") or "").upper()
                        if act_val == "BUY" and status_val in ("EXECUTED", "ORDER EXECUTION"):
                            avg_p = float(o.get("average_price") or o.get("price") or 0.0)
                            if avg_p > 0:
                                buy_orders_map[(stk_val, rt_val)] = {
                                    "entry_price": avg_p,
                                    "order_id": oid,
                                    "time": o.get("order_datetime") or "",
                                    "quantity": int(o.get("quantity", 65) or 65)
                                }
                        elif act_val == "SELL" and status_val in ("REQUESTED", "QUEUED", "PENDING", "TRIGGER_PENDING"):
                            sl_rate = float(o.get("stoploss") or o.get("price") or o.get("trigger_price") or 0.0)
                            if sl_rate > 0:
                                pending_sl_map[(stk_val, rt_val)] = sl_rate

                    # Build paired closed trades
                    buy_legs = [t for t in trades if isinstance(t, dict) and (t.get("action") or "").upper() == "BUY"]
                    sell_legs = [t for t in trades if isinstance(t, dict) and (t.get("action") or "").upper() == "SELL"]

                    paired = []
                    matched_sells = set()
                    for b in buy_legs:
                        stk = b.get("strike_price")
                        rt = b.get("right")
                        sym = b.get("stock_code", "NIFTY")
                        b_cost = float(b.get("average_cost", 0.0) or b.get("average_price", 0.0) or 0.0)
                        b_qty = int(b.get("quantity", 65) or 65)
                        b_time = order_time_map.get(b.get("order_id"), b.get("trade_date", ""))

                        # Determine lot size dynamically
                        lot_sz = 65
                        sym_upper = sym.upper()
                        if "SENSEX" in sym_upper or "BSESEN" in sym_upper:
                            lot_sz = 10
                        elif "CRUDE" in sym_upper:
                            lot_sz = 100
                        elif "NATGAS" in sym_upper or "NATURAL" in sym_upper:
                            lot_sz = 1250
                        elif "GOLD" in sym_upper:
                            lot_sz = 100

                        for s_idx, s in enumerate(sell_legs):
                            if s_idx in matched_sells:
                                continue
                            if s.get("strike_price") == stk and s.get("right") == rt:
                                matched_sells.add(s_idx)
                                s_cost = float(s.get("average_cost", 0.0) or s.get("average_price", 0.0) or 0.0)
                                s_qty = int(s.get("quantity", b_qty) or b_qty)
                                s_time = order_time_map.get(s.get("order_id"), s.get("trade_date", ""))
                                pts = round(s_cost - b_cost, 2)
                                gross = round(pts * b_qty, 2)
                                exp = b.get("expiry_date", "")
                                contract_name = f"{sym} {exp} {stk} {rt}"
                                paired.append({
                                    "id": b.get("order_id"),
                                    "date": datetime.now().strftime("%Y-%m-%d"),
                                    "contract": contract_name,
                                    "symbol": sym,
                                    "trend": "BULLISH" if (rt or "").upper() in ("CALL", "CE") else "BEARISH",
                                    "strategy": "ICICI Direct Execution",
                                    "entry_time": b_time.split(" ")[-1] if " " in str(b_time) else str(b_time),
                                    "exit_time": s_time.split(" ")[-1] if " " in str(s_time) else str(s_time),
                                    "entry_price": b_cost,
                                    "exit_price": s_cost,
                                    "entry_rate": b_cost,
                                    "exit_rate": s_cost,
                                    "points": pts,
                                    "lots": max(1, b_qty // lot_sz),
                                    "quantity": b_qty,
                                    "units": b_qty,
                                    "gross": gross,
                                    "charges": 0.0,
                                    "net": gross,
                                    "reason": "EXECUTED"
                                })
                                break

                    if paired:
                        # Intelligently merge broker trades into self.trade_history without deleting
                        # trades from other segments (e.g. MCX, BFO, or manual/reconciled trades)
                        paired_ids = {str(t.get("id")) for t in paired if t.get("id")}
                        preserved = [
                            t for t in self.trade_history
                            if str(t.get("id") or t.get("trade_id")) not in paired_ids and (
                                (t.get("symbol") or "").upper() not in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY") or
                                "MCX" in str(t.get("exchange_code") or "") or
                                "CRUDE" in (t.get("symbol") or "").upper() or
                                "GOLD" in (t.get("symbol") or "").upper() or
                                "NATGAS" in (t.get("symbol") or "").upper() or
                                t.get("is_manual", False)
                            )
                        ]
                        combined = list(preserved)
                        for p_tr in paired:
                            combined.append(p_tr)
                        combined.sort(key=lambda x: str(x.get("entry_time") or x.get("date") or ""))
                        self.trade_history = combined
                except Exception as e:
                    logger.error(f"Error fetching Breeze trades/orders: {e}")

            # 3. Fetch Real Open Positions
            try:
                pos_res = client.get_portfolio_positions() if client else None
                open_positions = []
                if isinstance(pos_res, dict):
                    succ = pos_res.get("Success")
                    if isinstance(succ, list):
                        open_positions = [
                            p for p in succ
                            if isinstance(p, dict) and abs(int(p.get("quantity", 0) or 0)) > 0
                        ]

                found_segments = set()
                if open_positions:
                    for p0 in open_positions:
                        # Filter out synthetic summary rows returned by Breeze (action == "NA", right == "-", or product_type == "N")
                        if str(p0.get("action", "")).upper() == "NA" or str(p0.get("right", "")).strip() in ("-", "", "NA") or p0.get("product_type") == "N":
                            continue

                        stk = p0.get("stock_code", "NIFTY")
                        rt = p0.get("right", "Call")
                        exp = p0.get("expiry_date", "")
                        stk_px = str(p0.get("strike_price", "")).replace(".0", "")
                        qty = abs(int(p0.get("quantity", 0) or 0))
                        if qty <= 0:
                            continue

                        stk_upper = stk.upper()
                        if any(k in stk_upper for k in ("CRUDE", "NATGAS", "NATURAL")):
                            seg = "commodity"
                            lot_sz = 100 if "CRUDE" in stk_upper else 1250
                            sym_name = "CRUDEOIL" if "CRUDE" in stk_upper else "NATURALGAS"
                        elif any(k in stk_upper for k in ("GOLD", "SILVER")):
                            seg = "gold"
                            lot_sz = 100
                            sym_name = "GOLD"
                        elif "SENSEX" in stk_upper or "BSESEN" in stk_upper:
                            seg = "equity"
                            lot_sz = 10
                            sym_name = "SENSEX"
                        else:
                            seg = "equity"
                            lot_sz = 65
                            sym_name = stk

                        lots = max(1, qty // lot_sz)
                        order_id = p0.get("order_id") or f"OPEN-{seg}"

                        # Robust Entry Price Resolution:
                        entry_px = float(p0.get("average_price") or p0.get("average_cost") or p0.get("cost_price") or 0.0)
                        key = (stk_px, rt.upper())
                        matched_buy = buy_orders_map.get(key)
                        if entry_px <= 0.0 and matched_buy:
                            entry_px = float(matched_buy.get("entry_price") or 0.0)
                            order_id = matched_buy.get("order_id") or order_id

                        # Current LTP Resolution:
                        cur_px = float(p0.get("ltp") or p0.get("current_market_price") or p0.get("last_traded_price") or 0.0)

                        # If entry_price was null from broker (common in Breeze MCX), preserve existing entry if available
                        if entry_px <= 0.0:
                            prev_entry = float(self.active_trades.get(seg, {}).get("entry_price") or 0.0) if hasattr(self, "active_trades") and seg in self.active_trades else 0.0
                            if prev_entry > 0.0:
                                entry_px = prev_entry
                            elif cur_px > 0.0:
                                entry_px = cur_px

                        if cur_px <= 0.0:
                            cur_px = entry_px if entry_px > 0.0 else 20.0

                        # Stop Loss & Target Resolution:
                        sl_px = pending_sl_map.get(key)
                        if not sl_px:
                            sl_px = round(entry_px * 0.85, 2) if entry_px > 0 else 0.0
                        tgt_px = round(entry_px * 1.30, 2) if entry_px > 0 else 0.0

                        pos_obj = {
                            "id": order_id,
                            "trade_id": order_id,
                            "symbol": sym_name,
                            "contract": f"{stk} {exp} {stk_px} {rt}",
                            "trend": "BULLISH" if rt.upper() in ("CALL", "CE") else "BEARISH",
                            "entry_price": entry_px,
                            "entry_rate": entry_px,
                            "current_price": cur_px,
                            "target": tgt_px,
                            "sl": sl_px,
                            "stop_loss": sl_px,
                            "quantity": qty,
                            "units": qty,
                            "lots": lots,
                            "blocked_margin": round(entry_px * qty, 2),
                            "entry_time": (matched_buy and matched_buy.get("time")) or p0.get("order_datetime") or p0.get("trade_date") or "",
                            "pnl": round((cur_px - entry_px) * qty, 2) if entry_px > 0 else float(p0.get("pnl", 0.0) or 0.0),
                            "unrealized_pnl": round((cur_px - entry_px) * qty, 2) if entry_px > 0 else float(p0.get("pnl", 0.0) or 0.0),
                            "points": round(cur_px - entry_px, 2) if entry_px > 0 else 0.0,
                            "strategy": "ICICI Direct Open Position",
                            "segment": seg
                        }
                        # Resolve Kite trading symbol for robust real-time tick streaming
                        try:
                            from trading_engine.web.contract_data_manager import resolve_token_for_kite_symbol, _load_instruments
                            tok, _ = resolve_token_for_kite_symbol(pos_obj["contract"])
                            if tok:
                                for inst in _load_instruments():
                                    if inst.get("instrument_token") == tok:
                                        pos_obj["trading_symbol"] = inst.get("tradingsymbol")
                                        break
                        except Exception:
                            pass

                        if not hasattr(self, "active_trades"):
                            self.active_trades = {}
                        self.active_trades[seg] = pos_obj
                        found_segments.add(seg)

                        # Subscribe to live ticks for this open contract across feeds
                        try:
                            self._subscribe_active_contract(pos_obj["contract"])
                            if pos_obj.get("trading_symbol"):
                                self._subscribe_active_contract(pos_obj["trading_symbol"])
                        except Exception as e:
                            logger.warning(f"Error subscribing active contract {pos_obj['contract']}: {e}")

                # Segment-specific cleanup only when confirmed empty and not a manual open position
                if "equity" not in found_segments and hasattr(self, "active_trades") and "equity" in self.active_trades:
                    if not self.active_trades["equity"].get("is_manual", False):
                        logger.info("Broker reported 0 open equity positions: clearing active equity trade.")
                        self.active_trades.pop("equity", None)
                        self.equity_blocked_capital = 0.0
                        self.equity_available_capital = self.equity_capital

                if "commodity" not in found_segments and hasattr(self, "active_trades") and "commodity" in self.active_trades:
                    if mcx_trading_broker == "breeze" and not self.active_trades["commodity"].get("is_manual", False):
                        logger.info("Broker reported 0 open commodity positions: clearing active commodity trade.")
                        self.active_trades.pop("commodity", None)
                        self.commodity_blocked_capital = 0.0
                        self.commodity_available_capital = self.commodity_capital

                # Set primary active trade pointer
                if hasattr(self, "active_trades") and self.active_trades:
                    self.active_trade = next(iter(self.active_trades.values()))
                else:
                    self.active_trade = None
            except Exception as e:
                logger.error(f"Error processing Breeze positions: {e}")

            # 4. Fetch Real Zerodha Kite Positions & Margins for MCX Commodity
            try:
                from trading_engine.adapters.kite_adapter import default_kite_adapter
                if default_kite_adapter.is_configured():
                    k_client = default_kite_adapter.connect()
                    if k_client:
                        # 4a. Real Margins from Zerodha Kite
                        try:
                            k_margins = k_client.margins()
                            if isinstance(k_margins, dict):
                                comm_m = k_margins.get("commodity", {})
                                eq_m = k_margins.get("equity", {})

                                if mcx_trading_broker == "kite":
                                    k_avail = float(comm_m.get("available", {}).get("cash", 0.0) or comm_m.get("available", {}).get("live_balance", 0.0) or comm_m.get("net", 0.0) or 0.0)
                                    k_util = float(comm_m.get("utilised", {}).get("debits", 0.0) or 0.0)
                                    # Fallback to single/unified ledger in Zerodha Kite
                                    if k_avail <= 0.0 and eq_m:
                                        k_avail = float(eq_m.get("available", {}).get("live_balance", 0.0) or eq_m.get("available", {}).get("cash", 0.0) or eq_m.get("net", 0.0) or 0.0)
                                        k_util = float(eq_m.get("utilised", {}).get("debits", 0.0) or 0.0)

                                    self.allocated_commodity = round(k_avail + k_util, 2)
                                    self.blocked_commodity = round(k_util, 2)
                                    self.available_commodity = round(k_avail, 2)
                                    self.commodity_capital = self.allocated_commodity
                                    self.commodity_blocked_capital = self.blocked_commodity
                                    self.commodity_available_capital = self.available_commodity
                                    self.commodity_initial_capital = self.allocated_commodity

                                if gold_trading_broker == "kite":
                                    self.gold_capital = self.allocated_commodity
                                    self.gold_blocked_capital = self.blocked_commodity
                                    self.gold_available_capital = self.available_commodity
                                    self.gold_initial_capital = self.allocated_commodity

                                if idx_trading_broker == "kite" and eq_m:
                                    k_avail_eq = float(eq_m.get("available", {}).get("live_balance", 0.0) or eq_m.get("available", {}).get("cash", 0.0) or eq_m.get("net", 0.0) or 0.0)
                                    k_util_eq = float(eq_m.get("utilised", {}).get("debits", 0.0) or 0.0)
                                    self.allocated_fno = round(k_avail_eq + k_util_eq, 2)
                                    self.blocked_fno = round(k_util_eq, 2)
                                    self.available_fno = round(k_avail_eq, 2)
                                    self.equity_capital = self.allocated_fno
                                    self.equity_blocked_capital = self.blocked_fno
                                    self.equity_available_capital = self.available_fno
                                    self.equity_initial_capital = self.allocated_fno

                                self.total_liquid_funds = round(self.allocated_fno + self.allocated_commodity + self.unallocated_balance, 2)
                        except Exception as ekm:
                            logger.debug(f"Kite margins query skipped: {ekm}")

                        # 4b. Real Positions from Zerodha
                        try:
                            k_pos = k_client.positions()
                            if isinstance(k_pos, dict):
                                k_net = k_pos.get("net", [])
                                k_day = k_pos.get("day", [])
                                # Open MCX positions
                                for p in k_net:
                                    p_exch = str(p.get("exchange") or "").upper()
                                    p_tsym = str(p.get("tradingsymbol") or "").upper()
                                    if p_exch == "MCX" or any(k in p_tsym for k in ("CRUDE", "GOLD", "NATGAS")):
                                        p_qty = int(p.get("quantity", 0) or 0)
                                        if abs(p_qty) > 0:
                                            p_entry = float(p.get("average_price") or p.get("buy_price") or 0.0)
                                            p_cur = float(p.get("last_price") or p_entry)
                                            p_pnl = float(p.get("pnl") or (p_cur - p_entry) * p_qty)
                                            p_seg = "gold" if "GOLD" in p_tsym else "commodity"
                                            p_lot_sz = 100 if "CRUDE" in p_tsym else (1250 if "NAT" in p_tsym else 100)
                                            pos_k = {
                                                "id": f"KITE-{p_tsym}",
                                                "trade_id": f"KITE-{p_tsym}",
                                                "symbol": "CRUDEOIL" if "CRUDE" in p_tsym else ("NATURALGAS" if "NAT" in p_tsym else "GOLD"),
                                                "contract": f"{p_tsym} (MCX)",
                                                "trading_symbol": p_tsym,
                                                "trend": "BULLISH" if p_qty > 0 else "BEARISH",
                                                "entry_price": p_entry,
                                                "entry_rate": p_entry,
                                                "current_price": p_cur,
                                                "target": round(p_entry * 1.30, 2),
                                                "sl": round(p_entry * 0.85, 2),
                                                "stop_loss": round(p_entry * 0.85, 2),
                                                "quantity": abs(p_qty),
                                                "units": abs(p_qty),
                                                "lots": max(1, abs(p_qty) // p_lot_sz),
                                                "blocked_margin": round(p_entry * abs(p_qty), 2),
                                                "entry_time": datetime.now().strftime("%H:%M:%S"),
                                                "pnl": p_pnl,
                                                "unrealized_pnl": p_pnl,
                                                "points": round(p_cur - p_entry, 2),
                                                "strategy": "Zerodha Kite Execution",
                                                "segment": p_seg,
                                                "trading_broker": "kite"
                                            }
                                            if not hasattr(self, "active_trades"):
                                                self.active_trades = {}
                                            self.active_trades[p_seg] = pos_k
                                            self.active_trade = pos_k

                                # Closed intraday trades from Zerodha day positions
                                for dp in k_day:
                                    dp_exch = str(dp.get("exchange") or "").upper()
                                    dp_tsym = str(dp.get("tradingsymbol") or "").upper()
                                    if dp_exch == "MCX" or any(k in dp_tsym for k in ("CRUDE", "GOLD", "NATGAS")):
                                        dp_qty = int(dp.get("quantity", 0) or 0)
                                        buy_q = int(dp.get("day_buy_quantity", 0) or 0)
                                        sell_q = int(dp.get("day_sell_quantity", 0) or 0)
                                        if dp_qty == 0 and (buy_q > 0 and sell_q > 0):
                                            trade_uid = f"KITE_DAY_{dp_tsym}_{datetime.now().strftime('%Y%m%d')}"
                                            if not any(str(t.get("id")) == trade_uid for t in self.trade_history):
                                                dp_entry = float(dp.get("day_buy_price") or dp.get("average_price") or 0.0)
                                                dp_exit = float(dp.get("day_sell_price") or 0.0)
                                                dp_realised = float(dp.get("realised") or dp.get("pnl") or 0.0)
                                                dp_lot_sz = 100 if "CRUDE" in dp_tsym else (1250 if "NAT" in dp_tsym else 100)
                                                dp_units = max(buy_q, sell_q)
                                                self.trade_history.append({
                                                    "id": trade_uid,
                                                    "date": datetime.now().strftime("%Y-%m-%d"),
                                                    "contract": f"{dp_tsym} (MCX)",
                                                    "symbol": "CRUDEOIL" if "CRUDE" in dp_tsym else ("NATURALGAS" if "NAT" in dp_tsym else "GOLD"),
                                                    "trend": "BULLISH",
                                                    "strategy": "Zerodha Kite Execution",
                                                    "entry_time": "--",
                                                    "exit_time": datetime.now().strftime("%H:%M:%S"),
                                                    "entry_price": dp_entry,
                                                    "exit_price": dp_exit,
                                                    "entry_rate": dp_entry,
                                                    "exit_rate": dp_exit,
                                                    "points": round(dp_realised / dp_units, 2) if dp_units > 0 else 0.0,
                                                    "lots": max(1, dp_units // dp_lot_sz),
                                                    "quantity": dp_units,
                                                    "units": dp_units,
                                                    "gross": dp_realised,
                                                    "charges": 0.0,
                                                    "net": dp_realised,
                                                    "reason": "EXECUTED",
                                                    "trading_broker": "kite"
                                                })
                        except Exception as ekp:
                            logger.debug(f"Kite positions query skipped: {ekp}")
            except Exception as ek:
                logger.debug(f"Kite broker sync skipped: {ek}")

            # Note: Index Quotes are streamed continuously via Zero-REST-call WebSocket ticks (on_tick),
            # strictly protecting the daily 5,000 Breeze REST call limit.

            self.last_broker_sync = datetime.now().strftime("%H:%M:%S")
            self.save_state()

            parts = []
            if idx_trading_broker == "breeze":
                parts.append(f"🏦 ICICI ({self.bank_account})")
            elif idx_trading_broker == "kite":
                kite_user = getattr(default_kite_adapter, "user_name", None) or "Zerodha"
                parts.append(f"🪁 Zerodha ({kite_user})")

            if mcx_trading_broker == "kite":
                parts.append("🪁 Zerodha (MCX)")
            elif mcx_trading_broker == "breeze" and idx_trading_broker != "breeze":
                parts.append("🏦 ICICI (MCX)")

            broker_display = " | ".join(parts) if parts else f"🏦 ICICI Direct ({self.bank_account})"

            return {
                "status": "ok",
                "broker_name": self.broker_name,
                "broker_display": broker_display,
                "trading_broker_index": idx_trading_broker,
                "trading_broker_mcx": mcx_trading_broker,
                "trading_broker_gold": gold_trading_broker,
                "feed_broker_index": get_feed_broker_for_group("index"),
                "feed_broker_mcx": get_feed_broker_for_group("mcx"),
                "feed_broker_gold": get_feed_broker_for_group("gold"),
                "bank_account": self.bank_account,
                "allocated_fno": self.allocated_fno,
                "blocked_fno": self.blocked_fno,
                "available_fno": self.available_fno,
                "allocated_commodity": self.allocated_commodity,
                "blocked_commodity": self.blocked_commodity,
                "available_commodity": self.available_commodity,
                "unallocated_balance": self.unallocated_balance,
                "total_liquid_funds": self.total_liquid_funds,
                "trades_count": len(self.trade_history),
                "last_broker_sync": self.last_broker_sync,
            }
        except Exception as e:
            logger.error(f"Error in sync_broker_data: {e}", exc_info=True)
            return {"status": "error", "message": str(e)}

    def record_manual_trade(self, trade_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Records or reconciles a trade executed directly on the broker (e.g. ICICI Direct Web/App)
        so it immediately appears in Trade Details, stats, and real-time PnL.
        Supports both closed trades and active open positions across Commodity (MCX), Equity (NFO/BFO), and Gold.
        """
        try:
            symbol = str(trade_data.get("symbol") or "CRUDEOIL").upper()
            contract = str(trade_data.get("contract") or "").strip()
            trend = str(trade_data.get("trend") or "BULLISH").upper()
            if trend in ("CE", "CALL", "BUY", "LONG"):
                trend = "BULLISH"
            elif trend in ("PE", "PUT", "SELL", "SHORT"):
                trend = "BEARISH"

            entry_rate = float(trade_data.get("entry_rate") or trade_data.get("entry_price") or 0.0)
            exit_rate_raw = trade_data.get("exit_rate") or trade_data.get("exit_price")
            exit_rate = float(exit_rate_raw) if exit_rate_raw is not None and str(exit_rate_raw).strip() != "" else None
            is_open = bool(trade_data.get("is_open", exit_rate is None or exit_rate <= 0))

            # Dynamic lot size determination
            lot_sz = 65
            sym_upper = symbol.upper()
            if "CRUDE" in sym_upper:
                lot_sz = 100
            elif "NATGAS" in sym_upper or "NATURAL" in sym_upper:
                lot_sz = 1250
            elif "GOLD" in sym_upper:
                lot_sz = 100
            elif "SENSEX" in sym_upper:
                lot_sz = 10

            lots = int(trade_data.get("lots") or 1)
            units = int(trade_data.get("quantity") or trade_data.get("units") or (lots * lot_sz))
            if units <= 0:
                units = lots * lot_sz

            now_str = datetime.now().strftime("%H:%M:%S")
            entry_time = str(trade_data.get("entry_time") or now_str)
            exit_time = str(trade_data.get("exit_time") or now_str) if not is_open else None
            today_str = str(trade_data.get("date") or datetime.now().strftime("%Y-%m-%d"))

            trade_id = str(trade_data.get("id") or trade_data.get("trade_id") or f"MAN_{symbol[:3]}_{datetime.now().strftime('%Y%m%d_%H%M%S')}")
            charges = float(trade_data.get("charges") or 0.0)
            strategy = str(trade_data.get("strategy") or "ICICI Direct Execution")

            if not contract:
                contract = f"{symbol} Manual Trade"

            seg = "commodity" if any(k in sym_upper for k in ("CRUDE", "NATGAS", "NATURAL")) else ("gold" if "GOLD" in sym_upper else "equity")

            if is_open:
                # Active open position
                pos_obj = {
                    "id": trade_id,
                    "trade_id": trade_id,
                    "symbol": symbol,
                    "contract": contract,
                    "trend": trend,
                    "entry_price": entry_rate,
                    "entry_rate": entry_rate,
                    "current_price": entry_rate,
                    "target": round(entry_rate * 1.30, 2),
                    "sl": round(entry_rate * 0.85, 2),
                    "stop_loss": round(entry_rate * 0.85, 2),
                    "quantity": units,
                    "units": units,
                    "lots": lots,
                    "blocked_margin": round(entry_rate * units, 2),
                    "entry_time": entry_time,
                    "pnl": 0.0,
                    "unrealized_pnl": 0.0,
                    "points": 0.0,
                    "strategy": strategy,
                    "segment": seg,
                    "is_manual": True
                }
                if not hasattr(self, "active_trades"):
                    self.active_trades = {}
                self.active_trades[seg] = pos_obj
                self.active_trade = pos_obj

                if seg == "commodity":
                    self.commodity_blocked_capital = pos_obj["blocked_margin"]
                    self.commodity_available_capital = max(0.0, self.commodity_capital - self.commodity_blocked_capital)
                elif seg == "equity":
                    self.equity_blocked_capital = pos_obj["blocked_margin"]
                    self.equity_available_capital = max(0.0, self.equity_capital - self.equity_blocked_capital)

                try:
                    self._subscribe_active_contract(contract)
                except Exception:
                    pass

                self.save_state()
                logger.info(f"Recorded open manual broker position {trade_id} ({contract}) | Units={units}")
                return {"status": "ok", "type": "open", "trade": pos_obj}
            else:
                # Closed trade
                eff_exit = exit_rate if exit_rate is not None else entry_rate
                pts = round((eff_exit - entry_rate) if trend == "BULLISH" else (entry_rate - eff_exit), 2)
                gross = round(pts * units, 2)
                net = round(gross - charges, 2)

                closed_rec = {
                    "id": trade_id,
                    "date": today_str,
                    "contract": contract,
                    "symbol": symbol,
                    "trend": trend,
                    "strategy": strategy,
                    "entry_time": entry_time,
                    "exit_time": exit_time,
                    "entry_price": entry_rate,
                    "exit_price": eff_exit,
                    "entry_rate": entry_rate,
                    "exit_rate": eff_exit,
                    "points": pts,
                    "lots": lots,
                    "quantity": units,
                    "units": units,
                    "gross": gross,
                    "charges": charges,
                    "net": net,
                    "reason": "EXECUTED",
                    "is_manual": True
                }

                # Deduplication / update
                found_idx = None
                for idx, tr in enumerate(self.trade_history):
                    if tr.get("id") == trade_id or tr.get("trade_id") == trade_id:
                        found_idx = idx
                        break

                if found_idx is not None:
                    self.trade_history[found_idx] = closed_rec
                else:
                    self.trade_history.append(closed_rec)

                # Clear from active_trades if matching
                if hasattr(self, "active_trades") and seg in self.active_trades:
                    if self.active_trades[seg].get("id") == trade_id or self.active_trades[seg].get("contract") == contract:
                        self.active_trades.pop(seg, None)
                        if not self.active_trades:
                            self.active_trade = None

                # Update capital balances
                if seg == "commodity":
                    self.commodity_capital = round(self.commodity_capital + net, 2)
                    self.commodity_blocked_capital = 0.0
                    self.commodity_available_capital = self.commodity_capital
                elif seg == "gold":
                    self.gold_capital = round(self.gold_capital + net, 2)
                    self.gold_blocked_capital = 0.0
                    self.gold_available_capital = self.gold_capital
                else:
                    self.equity_capital = round(self.equity_capital + net, 2)
                    self.equity_blocked_capital = 0.0
                    self.equity_available_capital = self.equity_capital

                self.capital = round(self.equity_capital + self.commodity_capital, 2)
                self.save_state()
                logger.info(f"Recorded closed manual broker trade {trade_id} ({contract}) | PnL: ₹{net:,.2f}")
                return {"status": "ok", "type": "closed", "trade": closed_rec}
        except Exception as e:
            logger.error(f"Error in record_manual_trade: {e}", exc_info=True)
            return {"status": "error", "message": str(e)}

    def delete_trade(self, trade_id: str) -> Dict[str, Any]:
        """Removes a specific trade record from trade_history by ID."""
        try:
            tid = str(trade_id).strip()
            orig_len = len(self.trade_history)
            self.trade_history = [t for t in self.trade_history if str(t.get("id") or t.get("trade_id")) != tid]
            removed = orig_len - len(self.trade_history)

            # Also check active trades
            if hasattr(self, "active_trades"):
                for k in list(self.active_trades.keys()):
                    if str(self.active_trades[k].get("id") or self.active_trades[k].get("trade_id")) == tid:
                        self.active_trades.pop(k, None)
                        removed += 1
            if self.active_trade and str(self.active_trade.get("id") or self.active_trade.get("trade_id")) == tid:
                self.active_trade = None

            self.save_state()
            return {"status": "ok", "removed": removed, "trade_id": tid}
        except Exception as e:
            logger.error(f"Error in delete_trade: {e}")
            return {"status": "error", "message": str(e)}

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
        if "mcx" in s or "commodity" in s or "crude" in s or "natural" in s:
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

    def get_state(self) -> Dict[str, Any]:
        """
        Returns complete real-time live trading state.
        STRICT RATE-LIMIT COMPLIANT: ZERO REST API calls are performed here.
        All data is served strictly from memory/cache and updated via WebSocket ticks.
        Unrealized P&L is calculated 100% offline.
        """
        # Offline Unrealized P&L calculation for active positions (0 REST calls)
        if hasattr(self, "active_trades") and self.active_trades:
            for seg_key, pos in self.active_trades.items():
                is_comm = self._is_commodity_trade(pos)
                if is_comm:
                    entry_px = float(pos.get("entry_price") or pos.get("entry_rate") or 0.0)
                    cur_px = float(pos.get("current_price") or entry_px)
                    qty = int(pos.get("quantity") or pos.get("units") or 100)
                    pts = round(cur_px - entry_px, 2)
                    u_pnl = round(pts * qty, 2)
                    pos["points"] = pts
                    pos["unrealized_pnl"] = u_pnl
                    pos["current_pnl"] = u_pnl
                else:
                    entry_px = float(pos.get("entry_price") or pos.get("entry_rate") or 0.0)
                    cur_px = float(pos.get("current_price") or entry_px)
                    qty = int(pos.get("quantity") or pos.get("units") or 65)
                    spot_px = float(self.current_spot or 0.0)
                    spot_entry = float(pos.get("spot_at_entry") or spot_px)
                    from trading_engine.web.contract_data_manager import get_live_price_from_bus
                    bus_px = get_live_price_from_bus(pos.get("contract", ""))
                    if not bus_px and pos.get("trading_symbol"):
                        bus_px = get_live_price_from_bus(pos.get("trading_symbol"))
                    if not bus_px:
                        bus_px = get_live_price_from_bus(pos.get("contract", "").replace(" ", ""))
                    if bus_px and float(bus_px) > 0:
                        cur_px = float(bus_px)
                        pos["current_price"] = cur_px
                        pos["has_live_option_tick"] = True

                    pts = round(cur_px - entry_px, 2)
                    u_pnl = round(pts * qty, 2)
                    pos["points"] = pts
                    pos["unrealized_pnl"] = u_pnl
                    pos["current_pnl"] = u_pnl
            if self.active_trades and (not self.active_trade or self.active_trade.get("id") != next(iter(self.active_trades.values())).get("id")):
                self.active_trade = next(iter(self.active_trades.values()))
        elif self.active_trade:
            pos = self.active_trade
            entry_px = float(pos.get("entry_price") or pos.get("entry_rate") or 0.0)
            cur_px = float(pos.get("current_price") or entry_px)
            qty = int(pos.get("quantity") or pos.get("units") or 65)
            from trading_engine.web.contract_data_manager import get_live_price_from_bus
            bus_px = get_live_price_from_bus(pos.get("contract", ""))
            if not bus_px and pos.get("trading_symbol"):
                bus_px = get_live_price_from_bus(pos.get("trading_symbol"))
            if not bus_px:
                bus_px = get_live_price_from_bus(pos.get("contract", "").replace(" ", ""))
            if bus_px and float(bus_px) > 0:
                cur_px = float(bus_px)
                pos["current_price"] = cur_px
                pos["has_live_option_tick"] = True
            pts = round(cur_px - entry_px, 2)
            u_pnl = round(pts * qty, 2)
            pos["points"] = pts
            pos["unrealized_pnl"] = u_pnl
            pos["current_pnl"] = u_pnl

        today_str = datetime.now().strftime("%Y-%m-%d")
        all_tr = list(self.trade_history)
        today_tr = [t for t in all_tr if t.get("date") == today_str]

        tot_gross = round(sum(t.get("gross", 0.0) for t in all_tr), 2)
        tot_charges = round(sum(t.get("charges", 0.0) for t in all_tr), 2)
        tot_net = round(sum(t.get("net", 0.0) for t in all_tr), 2)
        wins = sum(1 for t in all_tr if t.get("net", 0.0) >= 0)
        losses = sum(1 for t in all_tr if t.get("net", 0.0) < 0)
        win_rate = round((wins / len(all_tr)) * 100.0, 1) if all_tr else 0.0

        today_net = round(sum(t.get("net", 0.0) for t in today_tr), 2)
        equity_trades = [t for t in all_tr if not self._is_commodity_trade(t)]
        commodity_trades = [t for t in all_tr if self._is_commodity_trade(t)]
        equity_net_pnl = sum(t.get("net", 0.0) for t in equity_trades)
        commodity_net_pnl = sum(t.get("net", 0.0) for t in commodity_trades)
        idx_cnt, comm_cnt, tot_cnt = self.get_today_trade_counts(today_str)
        idx_allowed, idx_reason, idx_dyn_status = self.check_index_dynamic_trade_allowed(datetime.now(), today_str)
        comm_allowed, comm_reason, comm_dyn_status = self.check_commodity_dynamic_trade_allowed(datetime.now(), today_str)

        # Monthly breakdown
        monthly_map: Dict[str, Dict[str, Any]] = {}
        for t in all_tr:
            m_key = t.get("date", "")[:7] or datetime.now().strftime("%Y-%m")
            if m_key not in monthly_map:
                monthly_map[m_key] = {"month": m_key, "trades": 0, "wins": 0, "losses": 0, "gross": 0.0, "charges": 0.0, "net": 0.0}
            m = monthly_map[m_key]
            m["trades"] += 1
            if t.get("net", 0.0) >= 0:
                m["wins"] += 1
            else:
                m["losses"] += 1
            m["gross"] = round(m["gross"] + t.get("gross", 0.0), 2)
            m["charges"] = round(m["charges"] + t.get("charges", 0.0), 2)
            m["net"] = round(m["net"] + t.get("net", 0.0), 2)

        for m in monthly_map.values():
            m["winRate"] = f"{(m['wins'] / m['trades']) * 100.0:.1f}%" if m["trades"] > 0 else "0.0%"

        from trading_engine.adapters.broker_router import (
            get_trading_broker_for_group,
            get_feed_broker_for_group,
        )
        from trading_engine.adapters.kite_adapter import default_kite_adapter
        idx_trading = get_trading_broker_for_group("index")
        mcx_trading = get_trading_broker_for_group("mcx")
        gold_trading = get_trading_broker_for_group("gold")
        idx_feed = get_feed_broker_for_group("index")
        mcx_feed = get_feed_broker_for_group("mcx")
        gold_feed = get_feed_broker_for_group("gold")

        kite_user = getattr(default_kite_adapter, "user_name", None) or "Zerodha"
        parts = []
        if idx_trading == "breeze":
            parts.append(f"🏦 ICICI ({self.bank_account})")
        elif idx_trading == "kite":
            parts.append(f"🪁 Zerodha ({kite_user})")

        if mcx_trading == "kite":
            parts.append("🪁 Zerodha (MCX)")
        elif mcx_trading == "breeze" and idx_trading != "breeze":
            parts.append("🏦 ICICI (MCX)")

        broker_display = " | ".join(parts) if parts else f"🏦 ICICI Direct ({self.bank_account})"

        broker_info_data = {
            "broker_name": self.broker_name,
            "broker_display": broker_display,
            "trading_broker_index": idx_trading,
            "trading_broker_mcx": mcx_trading,
            "trading_broker_gold": gold_trading,
            "feed_broker_index": idx_feed,
            "feed_broker_mcx": mcx_feed,
            "feed_broker_gold": gold_feed,
            "bank_account": self.bank_account,
            "kite_user": kite_user,
            "connected": self.broker_connected,
            "allocated_fno": self.allocated_fno,
            "blocked_fno": self.blocked_fno,
            "available_fno": self.available_fno,
            "allocated_commodity": self.allocated_commodity,
            "blocked_commodity": self.blocked_commodity,
            "available_commodity": self.available_commodity,
            "unallocated_balance": self.unallocated_balance,
            "total_liquid_funds": self.total_liquid_funds,
            "last_broker_sync": self.last_broker_sync,
            "api_calls_count": self.api_calls_count,
            "api_quota_limit": self.api_quota_limit,
            "api_quota_remaining": max(0, self.api_quota_limit - self.api_calls_count)
        }

        summary = {
            "total_trades": len(all_tr),
            "wins": wins,
            "losses": losses,
            "win_rate": win_rate,
            "gross_pnl": tot_gross,
            "charges": tot_charges,
            "net_pnl": tot_net,
            "profit_factor": 99.0 if losses == 0 and wins > 0 else (round(tot_gross / abs(sum(t.get('gross', 0.0) for t in all_tr if t.get('gross', 0.0) < 0) or 1.0), 2)),
            "max_drawdown": 0.0,
            "avg_win": round(sum(t.get("net", 0.0) for t in all_tr if t.get("net", 0.0) > 0) / (wins or 1), 2),
            "avg_loss": round(sum(t.get("net", 0.0) for t in all_tr if t.get("net", 0.0) < 0) / (losses or 1), 2),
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
            "gold_trading_enabled": bool(self.gold_trading_enabled),
            "equity_trading_enabled": bool(self.equity_trading_enabled),
            "commodity_trading_enabled": bool(self.commodity_trading_enabled),
            "today_net": today_net,
            "today_trades_count": len(today_tr),
            "today_trades_index": idx_cnt,
            "today_trades_commodity": comm_cnt,
            "max_trades_total": self.max_trades_per_day,
            "max_trades_index": self.max_trades_index,
            "max_trades_commodity": self.max_trades_commodity,
            "max_trades_gold": self.max_trades_gold,
            "monthly_breakdown": list(monthly_map.values()),
            "today_trades": today_tr,
            "all_trades": all_tr,
            "broker_info": broker_info_data
        }

        return {
            "status": "armed" if self.is_armed else "disarmed",
            "is_armed": self.is_armed,
            "index_live_mode": self.index_live_mode,
            "commodity_live_mode": self.commodity_live_mode,
            "gold_live_mode": self.gold_live_mode,
            "recommendations": self.recommendations,
            "active_recommendation": self.get_active_recommendation(),
            "execution_mode": self.execution_mode,
            "active_trade": self.active_trade,
            "active_trades": list(self.active_trades.values()) if hasattr(self, "active_trades") else ([] if not self.active_trade else [self.active_trade]),
            "summary": summary,
            "broker_info": broker_info_data,
            "config": {
                "strategy": self.strategy,
                "capital": self.capital,
                "total_capital": self.capital,
                "blocked_capital": self.blocked_capital,
                "available_capital": self.available_capital,
                "initial_capital": self.initial_capital,
                "equity_capital": round(self.equity_capital, 2),
                "equity_initial_capital": round(self.equity_initial_capital, 2),
                "commodity_capital": round(self.commodity_capital, 2),
                "commodity_initial_capital": round(self.commodity_initial_capital, 2),
                "gold_capital": round(self.gold_capital, 2),
                "gold_initial_capital": round(self.gold_initial_capital, 2),
                "equity_trading_enabled": bool(self.equity_trading_enabled),
                "commodity_trading_enabled": bool(self.commodity_trading_enabled),
                "gold_trading_enabled": bool(self.gold_trading_enabled),
                "max_trades_per_day": self.max_trades_per_day,
                "max_trades_index": self.max_trades_index,
                "max_trades_commodity": self.max_trades_commodity,
                "max_trades_gold": self.max_trades_gold,
                "blocked_time_slots": self.blocked_time_slots,
                "symbol": self.symbol,
                "segment": "Multi-Segment (NSE Cash & MCX Commodity)",
                "contract": "Dynamic ATM (CE & PE)"
            },
            "buyer_strength": self.buyer_strength,
            "seller_strength": self.seller_strength,
            "current_spot": self.current_spot,
            "current_future": self.current_future,
            "indices": self.get_indices_list(),
            "market_segments": {
                "NSE Cash": "RUNNING" if self.is_market_open("NSE Cash") else "CLOSED",
                "NSE Futures": "RUNNING" if self.is_market_open("NSE Futures") else "CLOSED",
                "BSE Cash": "RUNNING" if self.is_market_open("BSE Cash") else "CLOSED",
                "MCX Commodity": "RUNNING" if self.is_market_open("MCX Commodity") else "CLOSED",
                "stock": "RUNNING" if self.is_market_open("NSE Cash") else "CLOSED",
                "crude": "RUNNING" if self.is_market_open("MCX Commodity") else "CLOSED",
            },
            "timestamp": datetime.now().isoformat()
        }

    def modify_active_trade(
        self,
        trade_id: Optional[str] = None,
        new_target: Optional[float] = None,
        new_sl: Optional[float] = None,
        new_entry_price: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Modifies Entry Price, Target, and/or Stop Loss for an active live trade."""
        target_trade = None
        if hasattr(self, "active_trades") and self.active_trades:
            if trade_id:
                for t in self.active_trades.values():
                    if t.get("id") == trade_id or t.get("trade_id") == trade_id or t.get("symbol") == trade_id or t.get("segment") == trade_id or t.get("contract") == trade_id:
                        target_trade = t
                        break
            if not target_trade:
                target_trade = next(iter(self.active_trades.values()))
        if not target_trade:
            target_trade = getattr(self, "active_trade", None)

        if not target_trade:
            return {"status": "error", "message": "No active live trade found to modify"}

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
                logger.info(f"✏️ [LIVE ENTRY MODIFIED] {target_trade.get('contract', '')}: ₹{old_en} -> ₹{new_en_val}")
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
            except (ValueError, TypeError) as e:
                return {"status": "error", "message": f"Invalid Stop Loss price: {e}"}

        if not updated:
            return {"status": "error", "message": "No modification parameters provided"}

        self.save_state()
        return {
            "status": "success",
            "message": " | ".join(msg_parts),
            "trade": target_trade,
            "entry_price": target_trade.get("entry_price"),
            "target": target_trade.get("target"),
            "sl": target_trade.get("sl"),
        }

    def edit_closed_trade(self, trade_id: str, updates: Dict[str, Any]) -> Dict[str, Any]:
        """Edits a closed live trade in trade_history and recalculates PnL/capital."""
        from trading_engine.core.trading_rules import apply_closed_trade_edits
        return apply_closed_trade_edits(self, trade_id, updates)


# Singleton accessor
live_trade_daemon = LiveTradeDaemon.get_instance()

