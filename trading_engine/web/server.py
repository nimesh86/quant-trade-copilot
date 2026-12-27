"""
Production FastAPI Web Server & Real-Time Engine Controller.
─────────────────────────────────────────────────────────────
Supports 5 Operating Modes:
  1. Predictor: Live AI Directional Bias, Target/Stop Barriers & Strike Recommendation
  2. Paper Trading: Virtual Execution with Statutory Iceberg Order Slicing & Real Costs
  3. Backtest: Walk-Forward Historical Strategy Evaluation & Report Viewer
  4. Live: Real Broker Execution via Zerodha Kite Connect
  5. Simulation: Real-time Replay of any historical date at custom speed (1x to 100x),
     simulating live ticks, generating live chart bars, AI signals, and executing paper trades!

Serves Mobile-First Responsive UI with TradingView-style Candlestick Chart,
Real-Time AI Signals, Option Chain Matrix, and Paper Portfolio Tracker.
"""

import os
import sys

# Prevent macOS Intel OpenMP threadpool suspension crash (__kmp_suspend_64 SIGSEGV)
os.environ["OMP_NUM_THREADS"] = "1"
os.environ["OPENBLAS_NUM_THREADS"] = "1"
os.environ["MKL_NUM_THREADS"] = "1"
os.environ["VECLIB_MAXIMUM_THREADS"] = "1"
os.environ["NUMEXPR_NUM_THREADS"] = "1"

import time
import json
import asyncio
import threading
from collections import deque
from datetime import datetime, timezone, time as dtime
from pathlib import Path
from typing import Dict, Any, List, Optional
import logging

logger = logging.getLogger("quant_server")

import numpy as np
import pandas as pd
from sqlalchemy import create_engine, text
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Query, Body, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, HTMLResponse, RedirectResponse
from fastapi.middleware.cors import CORSMiddleware
# Ensure trading_engine directory and project root are on sys.path
ENGINE_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = ENGINE_DIR.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(ENGINE_DIR))
WEB_DIR = Path(__file__).resolve().parent
if str(WEB_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DIR))

from trading_engine.core.keyvault import get_secret, set_secret
from trading_engine.core.app_config import app_config_manager

try:
    import trading_engine.web.contract_data_manager as _cdm
except ImportError:
    import contract_data_manager as _cdm

# Register module aliases in sys.modules so ANY import gets the same singleton instance
sys.modules["contract_data_manager"] = _cdm
sys.modules["web.contract_data_manager"] = _cdm
sys.modules["trading_engine.web.contract_data_manager"] = _cdm

search_contracts        = _cdm.search_contracts
fetch_today_candles     = _cdm.fetch_today_candles
fetch_contract_candles  = getattr(_cdm, "fetch_contract_candles", _cdm.fetch_today_candles)
is_pre_market           = _cdm.is_pre_market
is_market_open          = _cdm.is_market_open
get_today_str           = _cdm.get_today_str
get_live_ltp            = _cdm.get_live_ltp
update_forming_candle   = _cdm.update_forming_candle
get_forming_candle      = _cdm.get_forming_candle
register_contract_client   = _cdm.register_contract_client
unregister_contract_client = _cdm.unregister_contract_client
get_available_expiries     = _cdm.get_available_expiries
get_option_chain_data      = _cdm.get_option_chain_data
push_to_price_bus          = _cdm.push_to_price_bus
get_live_price_from_bus    = _cdm.get_live_price_from_bus
get_all_subscribed_symbols = _cdm.get_all_subscribed_symbols
get_contract_clients       = _cdm.get_contract_clients
get_all_live_prices        = _cdm.get_all_live_prices
get_contract_quote         = _cdm.get_contract_quote
resolve_spot_price         = _cdm.resolve_spot_price
update_live_index_spot     = _cdm.update_live_index_spot

try:
    import trading_engine.web.trend_event_manager as _tem
except ImportError:
    import trend_event_manager as _tem

sys.modules["trend_event_manager"] = _tem
sys.modules["web.trend_event_manager"] = _tem
sys.modules["trading_engine.web.trend_event_manager"] = _tem
record_trend_event      = _tem.record_trend_event
get_recent_trend_events = _tem.get_recent_trend_events

from config import EngineConfig
from adapters.backtest_adapter import BacktestAdapter
from adapters.paper_adapter import PaperAdapter

try:
    from execution.contract_engine import contract_engine
except ImportError:
    from trading_engine.execution.contract_engine import contract_engine

try:
    from trading_engine.live_engine.paper_trade_daemon import paper_daemon
except ImportError:
    from live_engine.paper_trade_daemon import paper_daemon

try:
    from trading_engine.live_engine.live_trade_daemon import live_trade_daemon
except ImportError:
    from live_engine.live_trade_daemon import live_trade_daemon

from trading_engine.core.auth_2fa import (
    verify_credentials, create_session, validate_session,
    revoke_session, extract_session_token, get_or_create_totp_secret,
    get_totp_uri, generate_qr_svg, set_master_pin, SESSION_TTL_SECONDS
)

app = FastAPI(title="AI Trader Autonomous Engine", version="2.5.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def add_no_cache_headers(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/static") or request.url.path == "/":
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


@app.middleware("http")
async def auth_2fa_guard_middleware(request: Request, call_next):
    """
    Zero-Trust 2FA Security Guard.
    Guards all sensitive endpoints (/api/*, /contract, etc.) behind 2FA session verification.
    """
    path = request.url.path

    # Whitelisted public assets & auth routes
    if (
        path in ("/", "/index.html", "/favicon.ico")
        or path.startswith("/static/")
        or path.startswith("/api/auth/")
        or path.startswith("/extension/")
        or path == "/api/vault/breeze-callback"
    ):
        return await call_next(request)

    # Validate 2FA session for all other routes
    token = extract_session_token(request)
    if not validate_session(token):
        if path.startswith("/api/"):
            return JSONResponse(
                status_code=401,
                content={"error": "Unauthorized. 2FA Authentication Required.", "authenticated": False}
            )
        else:
            return RedirectResponse(url="/", status_code=302)

    return await call_next(request)

STATIC_DIR = Path(__file__).resolve().parent / "static"
PAPER_STATE_FILE = Path(__file__).resolve().parent / "paper_trades_state.json"


def is_market_open_now() -> bool:
    """Returns True if NSE market is currently in active trading hours (09:15 - 15:30 IST on trading days)."""
    from trading_engine.core.trading_calendar import is_market_open as _cal_is_market_open
    return _cal_is_market_open(segment="NSE Cash")


def is_pre_market_today() -> bool:
    """Returns True if current time is before 09:15 AM IST on a valid trading day."""
    from trading_engine.core.trading_calendar import is_pre_market as _cal_is_pre_market
    return _cal_is_pre_market()


# Engine State Container
class EngineState:
    def __init__(self):
        self.cfg = EngineConfig()
        self.mode = "predictor" # 'predictor', 'paper', 'backtest', 'live', 'simulation'
        self.live_paper_adapter = PaperAdapter(self.cfg)
        self.sim_paper_adapter = PaperAdapter(self.cfg)
        self.db_engine = create_engine(self.cfg.db_url)
        
        # Real-time simulated/live market status
        self.current_spot = 0.0
        self.current_atr = 15.0
        self.current_rsi = 50.0
        self.current_vwap = 0.0
        
        # AI Predictor Output (Initialized dynamically on first tick or request)
        self.prediction = {
            "active": False,
            "status": "INITIALIZING",
            "message": "Initializing live market feed...",
            "suggested_strike": None,
            "direction": None,
            "bias": "INITIALIZING",
            "confidence_pct": 0,
            "model_1_score": 0.0,
            "model_2_status": "IDLE",
            "entry_range": "--",
            "entry_premium": 0,
            "target_premium": 0,
            "stop_loss_premium": 0,
            "expected_gain_pct": 0,
            "max_risk_pct": 0,
            "timestamp": datetime.now().isoformat(),
            "spot": 0.0,
            "atr": 0.0,
            "rsi": 50.0,
            "vwap": 0.0
        }

        # Simulation Replay Engine State
        self.simulation_active = False
        self.simulation_paused = False
        self.simulation_date = "2026-10-09"
        self.simulation_speed = 10
        self.simulation_task = None
        self.simulation_run_id = 0
        self.simulation_candles: List[Dict[str, Any]] = []
        self.simulation_markers: List[Dict[str, Any]] = []
        self.simulation_progress = {
            "current_bar": 0,
            "total_bars": 0,
            "current_time": "",
            "active": False,
            "paused": False
        }

        # Real-time intra-minute forming candle & live tick task
        self.forming_candle: Optional[Dict[str, Any]] = None
        self.tick_broadcaster_task = None

        # WebSocket clients pool
        self.active_websockets: List[WebSocket] = []

        # Parallel Strategy Detector
        from adapters.strategy_detector_adapter import StrategyDetectorAdapter
        self.strategy_detector = StrategyDetectorAdapter(self.cfg)

        # Restore persistent paper trading portfolio & trade history
        self.load_paper_state()

        # Cloudflare Tunnel Supervisor Pipeline
        self.tunnel_pipeline = None
        self.tunnel_task = None

    def save_paper_state(self):
        """Persists live paper adapter trades & balance to disk so user results are never lost."""
        try:
            data = {
                "capital": self.live_paper_adapter.capital,
                "trade_history": self.live_paper_adapter.trade_history,
                "updated_at": datetime.now().isoformat()
            }
            with open(PAPER_STATE_FILE, "w") as f:
                json.dump(data, f, indent=2, default=str)
        except Exception as e:
            print(f"Error saving paper trades state: {e}")

    def load_paper_state(self):
        """Restores persistent paper trading trades from disk."""
        if PAPER_STATE_FILE.exists():
            try:
                with open(PAPER_STATE_FILE, "r") as f:
                    data = json.load(f)
                    if "capital" in data and float(data["capital"]) > 0:
                        self.live_paper_adapter.capital = float(data["capital"])
                    if "trade_history" in data and isinstance(data["trade_history"], list):
                        self.live_paper_adapter.trade_history = data["trade_history"]
                        print(f"EngineState: Restored {len(self.live_paper_adapter.trade_history)} persistent paper trades. Capital: ₹{self.live_paper_adapter.capital:,.2f}", flush=True)
            except Exception as e:
                print(f"Error loading paper trades state: {e}")

    @property
    def paper_adapter(self) -> PaperAdapter:
        if self.mode == "simulation":
            return self.sim_paper_adapter
        return self.live_paper_adapter

    @paper_adapter.setter
    def paper_adapter(self, adapter: PaperAdapter):
        if self.mode == "simulation":
            self.sim_paper_adapter = adapter
        else:
            self.live_paper_adapter = adapter

state = EngineState()


def build_option_chain_data(spot: float, underlying: str = "NIFTY") -> Dict[str, Any]:
    """Builds 11-strike option chain around dynamic ATM using real option chain data."""
    try:
        from trading_engine.config import get_index_spec
    except ImportError:
        from config import get_index_spec

    spec = get_index_spec(underlying)
    oc = get_option_chain_data(
        underlying=underlying,
        spot_price=spot,
        fetch_broker_quotes=False,
        allow_synthetic_fallback=True,
    )
    raw_chain = oc.get("chain") or []
    atm_strike = oc.get("atm_strike") or int(round(spot / float(spec.get("strike_gap", 50))) * float(spec.get("strike_gap", 50)))

    # Narrow to ATM ± 5 strikes cleanly for compact dashboard view
    if len(raw_chain) > 11:
        mid = min(range(len(raw_chain)), key=lambda idx: abs(float(raw_chain[idx].get("strike", 0)) - atm_strike))
        raw_chain = raw_chain[max(0, mid - 5):min(len(raw_chain), mid + 6)]

    chain_rows = []
    for row in raw_chain:
        stk = row.get("strike", 0)
        c_leg = row.get("call") or {}
        p_leg = row.get("put") or {}
        chain_rows.append({
            "strike": stk,
            "is_atm": bool(row.get("is_atm", stk == atm_strike)),
            "expiry": oc.get("expiry"),
            "call_contract": c_leg.get("symbol") or c_leg.get("display_name"),
            "call_quote_timestamp": c_leg.get("quote_timestamp"),
            "call_ltp": c_leg.get("ltp") or 0.0,
            "call_iv": c_leg.get("iv") or 0.0,
            "call_delta": c_leg.get("delta") or 0.0,
            "call_oi": c_leg.get("oi") or 0,
            "call_volume": c_leg.get("volume") or 0,
            "call_source": c_leg.get("data_source", "LIVE"),
            "put_contract": p_leg.get("symbol") or p_leg.get("display_name"),
            "put_quote_timestamp": p_leg.get("quote_timestamp"),
            "put_ltp": p_leg.get("ltp") or 0.0,
            "put_iv": p_leg.get("iv") or 0.0,
            "put_delta": p_leg.get("delta") or 0.0,
            "put_oi": p_leg.get("oi") or 0,
            "put_volume": p_leg.get("volume") or 0,
            "put_source": p_leg.get("data_source", "LIVE"),
        })
    return {
        "underlying": spec.get("display_name", underlying),
        "spot": round(spot, 2),
        "atm_strike": atm_strike,
        "expiry": oc.get("expiry"),
        "chain": chain_rows,
    }


def update_dynamic_prediction(spot: float, atr: float, rsi: float = 50.0, vwap: float = 0.0) -> Dict[str, Any]:
    """Dynamically updates suggested strike, option premiums, and profit targets with zero lag."""
    if state.mode != "simulation" and not is_market_open_now():
        inactive = {
            "active": False,
            "status": "MARKET_CLOSED",
            "message": "Market is closed. Real-time AI suggestions resume at 09:15 AM IST.",
            "suggested_strike": None,
            "direction": None,
            "bias": "MARKET CLOSED",
            "confidence_pct": 0,
            "model_1_score": 0.0,
            "model_2_status": "IDLE",
            "entry_range": "--",
            "entry_premium": 0,
            "target_premium": 0,
            "stop_loss_premium": 0,
            "expected_gain_pct": 0,
            "max_risk_pct": 0,
            "timestamp": datetime.now().isoformat(),
            "spot": round(spot, 2),
            "atr": round(atr, 2),
            "rsi": round(rsi, 2),
            "vwap": round(vwap, 2)
        }
        state.prediction = inactive
        return inactive

    # In live mode, preserve true multi-factor model prediction from compute_live_market_prediction
    if state.mode != "simulation":
        curr = state.prediction
        if curr and curr.get("status") in ("NO_SETUP", "MARKET_CLOSED", "INSUFFICIENT_DATA"):
            curr["spot"] = round(spot, 2)
            curr["atr"] = round(atr, 2)
            curr["rsi"] = round(rsi, 2)
            curr["vwap"] = round(vwap, 2)
            return curr

        if curr and curr.get("active") and curr.get("suggested_strike"):
            last_spot = curr.get("spot", spot)
            delta = 0.55
            pts_diff = (spot - last_spot) if curr.get("direction") == "CALL" else (last_spot - spot)
            curr["spot"] = round(spot, 2)
            curr["entry_range"] = f"{round(spot - 4, 1)} - {round(spot + 4, 1)}"
            if pts_diff != 0 and curr.get("entry_premium"):
                new_prem = round(max(5.0, curr["entry_premium"] + (pts_diff * delta)), 1)
                curr["entry_premium"] = new_prem
            return curr

        return compute_live_market_prediction()

    # In simulation mode:
    atm_strike = int(round(spot / 50.0) * 50)
    is_bullish = rsi >= 50.0
    direction = "CALL" if is_bullish else "PUT"
    strike_code = "CE" if is_bullish else "PE"
    bias = ("BULLISH " + ("BREAKOUT" if rsi > 62 else "TREND")) if is_bullish else ("BEARISH " + ("BREAKDOWN" if rsi < 38 else "TREND"))
    conf = min(89.5, max(62.0, 60.0 + abs(rsi - 50.0) * 1.1))

    intrinsic_approx = (spot - atm_strike) if strike_code == "CE" else (atm_strike - spot)
    est_prem = max(20.0, round(atr * 5.2 + intrinsic_approx * 0.55, 1))
    tgt_pts = round(max(10.0, atr * 0.75), 1)
    sl_pts = round(max(6.0, atr * 0.45), 1)
    target_prem = round(est_prem + (tgt_pts * 0.55), 1)
    stop_prem = round(max(2.0, est_prem - (sl_pts * 0.40)), 1)
    exp_gain = round(((target_prem - est_prem) / est_prem) * 100, 1) if est_prem > 0 else 14.2
    max_risk = round(((est_prem - stop_prem) / est_prem) * 100, 1) if est_prem > 0 else 8.5

    pred = {
        "active": True,
        "status": "ACTIVE_SIGNAL",
        "direction": direction,
        "bias": bias,
        "confidence_pct": round(conf, 1),
        "model_1_score": round(conf / 100.0, 3),
        "model_2_status": "CONFIRMED_MOMENTUM" if conf > 75 else "MOMENTUM_WATCH",
        "suggested_strike": f"NIFTY {atm_strike} {strike_code}",
        "entry_range": f"{round(spot - 4, 1)} - {round(spot + 4, 1)}",
        "entry_premium": est_prem,
        "target_premium": target_prem,
        "stop_loss_premium": stop_prem,
        "expected_gain_pct": exp_gain,
        "max_risk_pct": max_risk,
        "timestamp": datetime.now().isoformat(),
        "spot": round(spot, 2),
        "atr": round(atr, 2),
        "rsi": round(rsi, 2),
        "vwap": round(vwap, 2)
    }
    state.prediction = pred
    return pred


def get_dynamic_strategy_suggestions() -> List[Dict[str, Any]]:
    """Enriches detected strategy suggestions with real-time calculated option premiums."""
    suggestions = []
    spot = state.current_spot
    atr = state.current_atr or 20.0
    for s in state.strategy_detector.active_suggestions:
        p = dict(s.gtt_payload)
        atm = int(round(spot / 50.0) * 50)
        p["current_spot"] = round(spot, 2)
        side = s.side
        dist = (spot - atm) if side == "CE" else (atm - spot)
        p["current_premium"] = max(15.0, round(atr * 5.0 + dist * 0.55, 1))
        suggestions.append(p)
    return suggestions


# ── Master Application Configuration Endpoints ────────────────────────────────

@app.get("/api/config")
async def get_app_config():
    """Returns master application configuration hierarchy."""
    return app_config_manager.get_config().to_dict()


@app.post("/api/config")
async def update_app_config(payload: Dict[str, Any] = Body(...)):
    """Updates master application configuration settings and persists to disk."""
    updated = app_config_manager.update(payload)
    return {
        "status": "ok",
        "message": "Configuration saved successfully",
        "config": updated.to_dict()
    }


@app.post("/api/config/reset")
async def reset_app_config():
    """Resets master application configuration to factory defaults."""
    cfg = app_config_manager.reset_defaults()
    return {
        "status": "ok",
        "message": "Configuration reset to defaults",
        "config": cfg.to_dict()
    }


# ── REST API Endpoints ────────────────────────────────────────────────────────

@app.get("/api/status")
async def get_status():
    """Returns engine system status, current mode, capital, and active trade."""
    if state.mode != "simulation":
        try:
            with state.db_engine.connect() as conn:
                row = conn.execute(text("SELECT close FROM minute_candles WHERE symbol = 'NIFTY-I' ORDER BY timestamp DESC LIMIT 1")).fetchone()
                if row and row[0]:
                    state.current_spot = float(row[0])
        except Exception:
            pass

    pos = state.paper_adapter.active_position
    summary = state.paper_adapter.get_portfolio_summary()

    # Calculate floating unrealized PnL if active position exists
    unrealized_pnl = 0.0
    if pos:
        side = pos["side"]
        current_px = state.current_spot
        entry_px = pos["entry_price"]
        pts = (current_px - entry_px) if side == "CE" else (entry_px - current_px)
        opt_pts = pts * 0.65
        unrealized_pnl = round(opt_pts * pos["units"], 2)

    try:
        from zoneinfo import ZoneInfo
        tz_kolkata = ZoneInfo("Asia/Kolkata")
    except Exception:
        from datetime import timezone, timedelta
        tz_kolkata = timezone(timedelta(hours=5, minutes=30))
    today_str = datetime.now(tz_kolkata).strftime("%Y-%m-%d")

    return {
        "mode": state.mode,
        "symbol": state.cfg.symbol,
        "server_date": today_str,
        "market_open": is_market_open_now(),
        "spot_price": round(state.current_spot, 2),
        "capital": round(state.paper_adapter.capital, 2),
        "paper_capital": round(state.live_paper_adapter.capital, 2),
        "simulation_capital": round(state.sim_paper_adapter.capital, 2),
        "unrealized_pnl": unrealized_pnl,
        "realized_pnl": round(state.paper_adapter.capital - state.cfg.initial_capital, 2),
        "total_trades": len(state.paper_adapter.trade_history),
        "win_rate": summary.get("win_rate", 0.0),
        "active_position": pos,
        "prediction": state.prediction,
        "option_chain": build_option_chain_data(state.current_spot),
        "iceberg_ceiling_lots": state.cfg.max_lots,
        "iceberg_leg_freeze": state.cfg.freeze_lots,
        "simulation": state.simulation_progress,
        "strategy_suggestions": get_dynamic_strategy_suggestions(),
        "strategy_count": len(state.strategy_detector.active_suggestions)
    }


@app.get("/api/strategy/suggestions")
async def get_strategy_suggestions():
    """Returns real-time strategy detection signals and GTT recommendations."""
    return {
        "active_suggestions": get_dynamic_strategy_suggestions(),
        "history": state.strategy_detector.detection_history,
        "detector_active": True,
        "strategies": [
            {
                "name": s.name,
                "enabled": getattr(s, "enabled", True),
                "is_indicator": hasattr(s, "indicator")
            }
            for s in state.strategy_detector.strategies
        ]
    }


@app.get("/api/strategy/list")
async def get_strategy_list():
    """Returns list of running strategies and indicators with their live statuses."""
    return {
        "strategies": [
            {
                "name": s.name,
                "enabled": getattr(s, "enabled", True),
                "is_indicator": hasattr(s, "indicator")
            }
            for s in state.strategy_detector.strategies
        ],
        "total_active": len([s for s in state.strategy_detector.strategies if getattr(s, "enabled", True)])
    }


@app.post("/api/strategy/plug")
async def plug_strategy(payload: Dict[str, Any] = Body(...)):
    """Plugs / hot-mounts an indicator or preset into the live engine with zero downtime."""
    strategy_id = str(payload.get("strategy_id") or payload.get("strategy_name") or payload.get("id") or "").lower()
    if not strategy_id:
        raise HTTPException(status_code=400, detail="Missing strategy_id or strategy_name.")

    if "bss_pro_v6" in strategy_id or "bss_v6" in strategy_id:
        from trading_engine.indicators.bss_pro_v6 import BSSProV6Indicator
        ind = BSSProV6Indicator()
        state.strategy_detector.register_indicator(ind, name="BSS_PRO_V6", cfg=payload.get("cfg"))
        return {"success": True, "strategy_name": "BSS_PRO_V6", "plugged": True, "strategies": [s.name for s in state.strategy_detector.strategies]}
    elif "bss_pro_v5" in strategy_id or "bss_v5" in strategy_id:
        from trading_engine.indicators.bss_pro_v5 import BSSProV5Indicator
        ind = BSSProV5Indicator()
        state.strategy_detector.register_indicator(ind, name="BSS_PRO_V5", cfg=payload.get("cfg"))
        return {"success": True, "strategy_name": "BSS_PRO_V5", "plugged": True, "strategies": [s.name for s in state.strategy_detector.strategies]}
    else:
        from trading_engine.indicators.presets import PresetsManager
        from trading_engine.runtime.compiler import QuantCompiler
        code = PresetsManager.get_preset_code(strategy_id)
        if not code:
            raise HTTPException(status_code=404, detail=f"Indicator '{strategy_id}' not found.")
        compiler = QuantCompiler()
        ind_cls, _ = compiler.compile_and_load(code)
        ind = ind_cls()
        strat_name = getattr(ind, "name", strategy_id.upper())
        state.strategy_detector.register_indicator(ind, name=strat_name, cfg=payload.get("cfg"))
        return {"success": True, "strategy_name": strat_name, "plugged": True, "strategies": [s.name for s in state.strategy_detector.strategies]}


@app.post("/api/strategy/unplug")
async def unplug_strategy(payload: Dict[str, Any] = Body(...)):
    """Unplugs a strategy or indicator at runtime with zero downtime."""
    strategy_name = payload.get("strategy_name") or payload.get("name")
    if not strategy_name:
        raise HTTPException(status_code=400, detail="Missing strategy_name in payload.")
    success = state.strategy_detector.unplug_indicator(strategy_name)
    return {
        "success": success,
        "strategy_name": strategy_name,
        "unplugged": success,
        "remaining_strategies": [s.name for s in state.strategy_detector.strategies]
    }


@app.post("/api/strategy/toggle")
async def toggle_strategy(payload: Dict[str, Any] = Body(...)):
    """Toggles a strategy or indicator on or off at runtime without unloading it."""
    strategy_name = payload.get("strategy_name") or payload.get("name")
    enabled = payload.get("enabled", True)
    if not strategy_name:
        raise HTTPException(status_code=400, detail="Missing strategy_name in payload.")
    success = state.strategy_detector.toggle_strategy(strategy_name, enabled)
    return {
        "success": success,
        "strategy_name": strategy_name,
        "enabled": enabled
    }


@app.post("/api/mode")
async def set_mode(payload: Dict[str, Any] = Body(...)):
    """Switches system operational mode."""
    target_mode = payload.get("mode", "").lower()
    if target_mode not in ["predictor", "paper", "backtest", "live", "simulation"]:
        raise HTTPException(status_code=400, detail="Invalid mode.")
    state.mode = target_mode
    if target_mode != "simulation":
        state.simulation_active = False
        state.simulation_paused = False
        if state.simulation_task and not state.simulation_task.done():
            state.simulation_task.cancel()
        state.simulation_progress["active"] = False
    await broadcast_state()
    return {"status": "success", "mode": state.mode}





def compute_live_market_prediction() -> Dict[str, Any]:
    """Dynamically computes real-time AI Direction, Technical Regimes, 
    True ATM Strike, and Realistic Option Targets from live minute candles."""
    # When market is closed and not in simulation, return inactive prediction (no suggestions)
    if state.mode != "simulation" and not is_market_open_now():
        inactive_pred = {
            "active": False,
            "status": "MARKET_CLOSED",
            "message": "Market is closed. Real-time AI suggestions resume at 09:15 AM IST.",
            "suggested_strike": None,
            "direction": None,
            "bias": "MARKET CLOSED",
            "confidence_pct": 0,
            "model_1_score": 0.0,
            "model_2_status": "IDLE",
            "entry_range": "--",
            "entry_premium": 0,
            "target_premium": 0,
            "stop_loss_premium": 0,
            "expected_gain_pct": 0,
            "max_risk_pct": 0,
            "timestamp": datetime.now().isoformat(),
            "spot": state.current_spot,
            "atr": state.current_atr,
            "rsi": state.current_rsi,
            "vwap": state.current_vwap
        }
        state.prediction = inactive_pred
        return inactive_pred

    try:
        try:
            from zoneinfo import ZoneInfo
            tz_kolkata = ZoneInfo("Asia/Kolkata")
        except Exception:
            from datetime import timezone, timedelta
            tz_kolkata = timezone(timedelta(hours=5, minutes=30))
        today_str = datetime.now(tz_kolkata).strftime("%Y-%m-%d")

        q = text("""
            SELECT timestamp, open, high, low, close, volume 
            FROM minute_candles 
            WHERE symbol = 'NIFTY-I'
              AND (timestamp AT TIME ZONE 'Asia/Kolkata')::date = :today_date
            ORDER BY timestamp DESC 
            LIMIT 60
        """)
        with state.db_engine.connect() as conn:
            df = pd.read_sql(q, conn, params={"today_date": today_str})

        if df.empty or len(df) < 5:
            insufficient_pred = {
                "active": False,
                "status": "INSUFFICIENT_DATA",
                "message": "Awaiting initial session bars (09:15 AM onwards)...",
                "suggested_strike": None,
                "direction": None,
                "bias": "GATHERING DATA",
                "confidence_pct": 0,
                "model_1_score": 0.0,
                "model_2_status": "AWAITING_BARS",
                "entry_range": "--",
                "entry_premium": 0,
                "target_premium": 0,
                "stop_loss_premium": 0,
                "expected_gain_pct": 0,
                "max_risk_pct": 0,
                "timestamp": datetime.now().isoformat(),
                "spot": state.current_spot,
                "atr": state.current_atr,
                "rsi": state.current_rsi,
                "vwap": state.current_vwap
            }
            state.prediction = insufficient_pred
            return insufficient_pred

        df = df.iloc[::-1].reset_index(drop=True)

        # 1. True Range & ATR
        df["tr"] = np.maximum(df["high"] - df["low"], 
                   np.maximum(abs(df["high"] - df["close"].shift(1)), 
                              abs(df["low"] - df["close"].shift(1))))
        atr = float(df["tr"].rolling(14, min_periods=3).mean().iloc[-1])
        if np.isnan(atr) or atr <= 0:
            atr = 18.5

        # 2. RSI (14)
        delta = df["close"].diff()
        gain = delta.clip(lower=0).rolling(14, min_periods=3).mean()
        loss = (-delta.clip(upper=0)).rolling(14, min_periods=3).mean()
        rs = gain / (loss + 1e-9)
        rsi = float((100 - (100 / (1 + rs))).iloc[-1])
        if np.isnan(rsi):
            rsi = 50.0

        # 3. Session VWAP & EMAs
        df["tp"] = (df["high"] + df["low"] + df["close"]) / 3.0
        vwap = float(((df["tp"] * df["volume"]).cumsum() / (df["volume"].cumsum() + 1e-9)).iloc[-1])
        ema9 = float(df["close"].ewm(span=9).mean().iloc[-1])
        ema21 = float(df["close"].ewm(span=21).mean().iloc[-1])
        close = float(df["close"].iloc[-1])

        # Update engine state indicators
        state.current_spot = close
        state.current_atr = round(atr, 2)
        state.current_rsi = round(rsi, 2)
        state.current_vwap = round(vwap, 2)

        # 4. Multi-Factor Directional Classification
        is_bullish = (close > vwap) and (ema9 >= ema21) and (rsi >= 52.0)
        is_bearish = (close < vwap) and (ema9 <= ema21) and (rsi <= 48.0)

        if not is_bullish and not is_bearish:
            no_setup_pred = {
                "active": False,
                "status": "NO_SETUP",
                "message": "Market in consolidation. No active high-conviction trade setup.",
                "suggested_strike": None,
                "direction": None,
                "bias": "CONSOLIDATION",
                "confidence_pct": 0,
                "model_1_score": 0.0,
                "model_2_status": "MOMENTUM_WATCH",
                "entry_range": "--",
                "entry_premium": 0,
                "target_premium": 0,
                "stop_loss_premium": 0,
                "expected_gain_pct": 0,
                "max_risk_pct": 0,
                "timestamp": datetime.now().isoformat(),
                "spot": round(close, 2),
                "atr": round(atr, 2),
                "rsi": round(rsi, 2),
                "vwap": round(vwap, 2)
            }
            state.prediction = no_setup_pred
            return no_setup_pred

        if is_bullish:
            direction = "CALL"
            bias = "BULLISH BREAKOUT" if rsi > 65 else "BULLISH TREND"
            conf = min(88.5, max(65.0, 60.0 + (rsi - 50.0) * 0.75 + min(15.0, (close - vwap) / max(1.0, atr) * 3.0)))
        else:
            direction = "PUT"
            bias = "BEARISH BREAKDOWN" if rsi < 35 else "BEARISH TREND"
            conf = min(88.5, max(65.0, 60.0 + (50.0 - rsi) * 0.75 + min(15.0, (vwap - close) / max(1.0, atr) * 3.0)))

        atm_strike = int(round(close / 50.0) * 50)
        strike_code = "CE" if direction == "CALL" else "PE"
        suggested_strike = f"NIFTY {atm_strike} {strike_code}"

        # 5. Look up real option premium if available in database or price cache
        opt_price = None
        try:
            q_opt = text("""
                SELECT close 
                FROM minute_candles 
                WHERE symbol LIKE 'NIFTY%' AND symbol LIKE :pat
                ORDER BY timestamp DESC 
                LIMIT 1
            """)
            with state.db_engine.connect() as conn:
                row = conn.execute(q_opt, {"pat": f"%{atm_strike}{strike_code}"}).fetchone()
                if row and row[0] and float(row[0]) > 2.0:
                    opt_price = float(row[0])
        except Exception:
            pass

        if opt_price is None or opt_price <= 0:
            opt_price = max(45.0, round(atr * 5.2, 1))

        tgt_pts = round(max(8.0, atr * 0.75 * 0.55), 1)
        sl_pts = round(max(5.0, atr * 1.25 * 0.40), 1)

        entry_prem = round(opt_price, 1)
        target_prem = round(entry_prem + tgt_pts, 1)
        stop_prem = round(max(2.0, entry_prem - sl_pts), 1)

        exp_gain_pct = round((tgt_pts / entry_prem) * 100, 1) if entry_prem > 0 else 14.2
        max_risk_pct = round((sl_pts / entry_prem) * 100, 1) if entry_prem > 0 else 8.5

        pred = {
            "active": True,
            "status": "ACTIVE_SIGNAL",
            "direction": direction,
            "bias": bias,
            "confidence_pct": round(conf, 1),
            "model_1_score": round(conf / 100.0, 3),
            "model_2_status": "CONFIRMED_TREND" if conf > 70 else "MOMENTUM_WATCH",
            "suggested_strike": suggested_strike,
            "entry_range": f"{int(close - 8):,} - {int(close + 8):,}",
            "entry_premium": entry_prem,
            "target_premium": target_prem,
            "stop_loss_premium": stop_prem,
            "expected_gain_pct": exp_gain_pct,
            "max_risk_pct": max_risk_pct,
            "timestamp": datetime.now().isoformat(),
            "spot": round(close, 2),
            "atr": round(atr, 2),
            "rsi": round(rsi, 2),
            "vwap": round(vwap, 2)
        }
        state.prediction = pred
        return pred

    except Exception:
        return state.prediction


@app.get("/api/prediction")
async def get_prediction():
    """Returns real-time AI Directional Prediction and Strike Suggestions."""
    if state.mode == "simulation":
        return state.prediction
    return compute_live_market_prediction()


@app.get("/api/candles")
async def get_candles(
    limit: int = Query(375, ge=10, le=1000),
    date: Optional[str] = Query(None),
    symbol: str = Query("NIFTY"),
):
    """Returns 1-minute spot candles for the requested date (or active session) with markers."""
    if state.mode == "simulation" and state.simulation_active and not date:
        return {
            "date": state.simulation_date,
            "candles": state.simulation_candles,
            "markers": state.simulation_markers
        }

    try:
        try:
            from zoneinfo import ZoneInfo
            tz_kolkata = ZoneInfo("Asia/Kolkata")
        except Exception:
            from datetime import timezone, timedelta
            tz_kolkata = timezone(timedelta(hours=5, minutes=30))
        now_ist = datetime.now(tz_kolkata)
        today_str = now_ist.strftime("%Y-%m-%d")

        from trading_engine.core.trading_calendar import is_trading_day as _cal_is_trading_day
        target_date = date.strip() if date and len(date.strip()) == 10 else None
        is_weekday = _cal_is_trading_day(now_ist.date())
        resolved_date = target_date or today_str

        def _fetch_nifty_candles_for_session(target_d: str):
            req_sym = (symbol or "NIFTY").strip().upper()
            _sym_aliases = {
                "SENSEX": ["SENSEX", "BSESEN", "BSE SENSEX"],
                "BANKNIFTY": ["BANKNIFTY", "NIFTY BANK"],
                "CRUDEOIL": ["CRUDEOIL", "CRUDEOIL-I"],
                "GOLD": ["GOLD", "GOLDM"],
            }
            sym_list = _sym_aliases.get(req_sym, ["NIFTY", "NIFTY 50"] if req_sym == "NIFTY" else [req_sym])
            start_ts = f"{target_d} 00:00:00+05:30"
            end_ts = f"{target_d} 23:59:59+05:30"
            is_pg = getattr(state.db_engine.dialect, "name", "") == "postgresql"
            with state.db_engine.connect() as conn:
                for s in sym_list:
                    if is_pg:
                        q_s = text("""
                            SELECT timestamp, open, high, low, close, volume 
                            FROM minute_candles 
                            WHERE symbol = :sym
                              AND timestamp >= :start_ts
                              AND timestamp <= :end_ts
                            ORDER BY timestamp ASC
                        """)
                        res_df = pd.read_sql(q_s, conn, params={"sym": s, "start_ts": start_ts, "end_ts": end_ts})
                    else:
                        q_s = text("""
                            SELECT timestamp, open, high, low, close, volume 
                            FROM minute_candles 
                            WHERE symbol = :sym
                              AND date(timestamp) = :d
                            ORDER BY timestamp ASC
                        """)
                        res_df = pd.read_sql(q_s, conn, params={"sym": s, "d": target_d})
                    if not res_df.empty:
                        return res_df

                # Fallback to tick_data with indexed timestamp range (never mix multiple symbols in one bucket)
                try:
                    for s in sym_list:
                        if is_pg:
                            q_t = text("""
                                SELECT 
                                    date_trunc('minute', timestamp) AS timestamp,
                                    (array_agg(price ORDER BY timestamp ASC))[1] AS open,
                                    MAX(price) AS high,
                                    MIN(price) AS low,
                                    (array_agg(price ORDER BY timestamp DESC))[1] AS close,
                                    CASE WHEN MAX(volume) > MIN(volume) THEN MAX(volume) - MIN(volume) ELSE COUNT(*) END AS volume
                                FROM tick_data
                                WHERE symbol = :sym
                                  AND timestamp >= :start_ts
                                  AND timestamp <= :end_ts
                                  AND (timestamp AT TIME ZONE 'Asia/Kolkata')::time >= '09:15:00'
                                  AND (timestamp AT TIME ZONE 'Asia/Kolkata')::time <= '15:30:00'
                                GROUP BY date_trunc('minute', timestamp)
                                ORDER BY timestamp ASC
                            """)
                            res_df = pd.read_sql(q_t, conn, params={"sym": s, "start_ts": start_ts, "end_ts": end_ts})
                        else:
                            q_t = text("""
                                SELECT timestamp, price, volume
                                FROM tick_data
                                WHERE symbol = :sym
                                  AND date(timestamp) = :d
                                ORDER BY timestamp ASC
                            """)
                            raw_df = pd.read_sql(q_t, conn, params={"sym": s, "d": target_d})
                            if not raw_df.empty:
                                raw_df["ts_dt"] = pd.to_datetime(raw_df["timestamp"])
                                res = raw_df.set_index("ts_dt").resample("1min").agg({
                                    "price": ["first", "max", "min", "last"],
                                    "volume": lambda x: int(x.max() - x.min()) if (len(x) > 0 and x.max() > x.min()) else len(x)
                                }).dropna()
                                res.columns = ["open", "high", "low", "close", "volume"]
                                res["timestamp"] = res.index
                                res_df = res.reset_index(drop=True)[["timestamp", "open", "high", "low", "close", "volume"]]
                            else:
                                res_df = pd.DataFrame()
                        if not res_df.empty:
                            return res_df
                except Exception as e:
                    print(f"Error fetching tick_data fallback in get_candles: {e}", flush=True)

            # Fallback to BacktestFeeder archive/parquet for historical dates (e.g. SENSEX, CRUDEOIL, GOLD)
            try:
                from trading_engine.backtest_engine.feeder import BacktestFeeder
                feeder_df = BacktestFeeder().load_spot_candles(req_sym, target_d, target_d)
                if feeder_df is not None and not feeder_df.empty:
                    if "timestamp" not in feeder_df.columns and "datetime" in feeder_df.columns:
                        feeder_df["timestamp"] = feeder_df["datetime"]
                    if "volume" not in feeder_df.columns:
                        feeder_df["volume"] = 0
                    return feeder_df[["timestamp", "open", "high", "low", "close", "volume"]]
            except Exception as e:
                print(f"Error fetching BacktestFeeder fallback in get_candles: {e}", flush=True)

            return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])

        if target_date:
            resolved_date = target_date
            if target_date == today_str and is_pre_market_today():
                df = pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])
            else:
                df = await asyncio.to_thread(_fetch_nifty_candles_for_session, target_date)
        else:
            if is_weekday and is_pre_market_today():
                resolved_date = today_str
                df = pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])
            else:
                resolved_date = today_str
                df = await asyncio.to_thread(_fetch_nifty_candles_for_session, today_str)
                if df.empty:
                    try:
                        is_pg = getattr(state.db_engine.dialect, "name", "") == "postgresql"
                        with state.db_engine.connect() as conn:
                            if is_pg:
                                q_latest = text("""
                                    SELECT d FROM (
                                        (SELECT (timestamp AT TIME ZONE 'Asia/Kolkata')::date as d FROM minute_candles WHERE symbol IN ('NIFTY-I', 'NIFTY', 'NIFTY 50') ORDER BY timestamp DESC LIMIT 1)
                                        UNION ALL
                                        (SELECT (timestamp AT TIME ZONE 'Asia/Kolkata')::date as d FROM tick_data WHERE symbol IN ('NIFTY', 'NIFTY 50', 'NIFTY-I') ORDER BY timestamp DESC LIMIT 1)
                                    ) combined
                                    ORDER BY d DESC LIMIT 1
                                """)
                            else:
                                q_latest = text("""
                                    SELECT d FROM (
                                        (SELECT date(timestamp) as d FROM minute_candles WHERE symbol IN ('NIFTY-I', 'NIFTY', 'NIFTY 50') ORDER BY timestamp DESC LIMIT 1)
                                        UNION ALL
                                        (SELECT date(timestamp) as d FROM tick_data WHERE symbol IN ('NIFTY', 'NIFTY 50', 'NIFTY-I') ORDER BY timestamp DESC LIMIT 1)
                                    ) combined ORDER BY d DESC LIMIT 1
                                """)
                            latest_row = conn.execute(q_latest).fetchone()
                            if latest_row and latest_row[0]:
                                resolved_date = str(latest_row[0])
                                df = _fetch_nifty_candles_for_session(resolved_date)
                    except Exception as e:
                        print(f"Error finding latest fallback date in get_candles: {e}", flush=True)

        candles = []
        if not df.empty and "timestamp" in df.columns:
            ts_series = pd.to_datetime(df["timestamp"])
            if ts_series.dt.tz is None:
                ts_series = ts_series.dt.tz_localize("UTC").dt.tz_convert("Asia/Kolkata")
            else:
                ts_series = ts_series.dt.tz_convert("Asia/Kolkata")
            df["timestamp"] = ts_series
            df = df.sort_values("timestamp").reset_index(drop=True)

            for _, row in df.iterrows():
                candles.append({
                    "time": row["timestamp"].strftime("%Y-%m-%d %H:%M"),
                    "timestamp": int(row["timestamp"].timestamp()),
                    "open": round(float(row["open"]), 2),
                    "high": round(float(row["high"]), 2),
                    "low": round(float(row["low"]), 2),
                    "close": round(float(row["close"]), 2),
                    "volume": int(row["volume"]),
                })

        # Append or update real-time forming candle if currently live during active market hours
        if is_market_open_now() and (resolved_date == today_str or not target_date or target_date == today_str):
            now_ts = int(now_ist.timestamp())
            bar_ts = (now_ts // 60) * 60
            if not state.forming_candle:
                spot = state.current_spot or (candles[-1]["close"] if candles else 22620.0)
                state.forming_candle = {
                    "time": bar_ts,
                    "open": spot,
                    "high": spot,
                    "low": spot,
                    "close": spot,
                    "volume": 0
                }
            fc = state.forming_candle
            if candles and candles[-1]["timestamp"] == fc["time"]:
                candles[-1]["high"] = max(candles[-1]["high"], round(fc["high"], 2))
                candles[-1]["low"] = min(candles[-1]["low"], round(fc["low"], 2))
                candles[-1]["close"] = round(fc["close"], 2)
            elif not candles or fc["time"] > candles[-1]["timestamp"]:
                candles.append({
                    "time": datetime.fromtimestamp(fc["time"], tz=tz_kolkata).strftime("%Y-%m-%d %H:%M"),
                    "timestamp": fc["time"],
                    "open": round(fc["open"], 2),
                    "high": round(fc["high"], 2),
                    "low": round(fc["low"], 2),
                    "close": round(fc["close"], 2),
                    "volume": int(fc.get("volume", 0)),
                })
            state.current_spot = fc["close"]
        elif candles:
            state.current_spot = candles[-1]["close"]

        markers = []
        target_adapter = state.sim_paper_adapter if (state.mode == "simulation") else state.live_paper_adapter
        for trade in target_adapter.trade_history:
            try:
                entry_time_str = str(trade.get("entry_time", ""))
                if not entry_time_str.startswith(resolved_date):
                    continue
                entry_dt = pd.to_datetime(trade.get("entry_time"))
                side = trade.get("side", "CE")
                markers.append({
                    "time": int(entry_dt.timestamp()),
                    "position": "belowBar" if side == "CE" else "aboveBar",
                    "color": "#00f2a9" if side == "CE" else "#ff3860",
                    "shape": "arrowUp" if side == "CE" else "arrowDown",
                    "text": f"▲ BUY {side} @ {trade.get('entry_price', 0):.0f}",
                    "type": f"ENTRY_{side}"
                })
                exit_dt = pd.to_datetime(trade.get("exit_time"))
                if exit_dt and pd.notna(exit_dt):
                    is_win = trade.get("is_win", False)
                    markers.append({
                        "time": int(exit_dt.timestamp()),
                        "position": "aboveBar" if is_win else "belowBar",
                        "color": "#00d2ff" if is_win else "#ff3860",
                        "shape": "flag",
                        "text": f"{'★ TGT' if is_win else '✖ SL'} {trade.get('net_pnl_inr', 0):+,.0f}",
                        "type": "EXIT_TARGET" if is_win else "EXIT_SL"
                    })
            except Exception:
                pass

        # Evaluate strategies on historical session using an isolated detector instance so state.strategy_detector is not mutated
        if target_date and candles:
            try:
                from strategy.amd_volume_profile import AMDVolumeProfileStrategy
                isolated_strat = AMDVolumeProfileStrategy(state.cfg)
                isolated_strat.reset_session()
                for idx_c, c_item in enumerate(candles):
                    try:
                        c_ts = pd.to_datetime(c_item["time"])
                        if c_ts.tz is None:
                            c_ts = c_ts.tz_localize("Asia/Kolkata")
                    except Exception:
                        c_ts = datetime.fromtimestamp(c_item["timestamp"])
                    b_eval = {
                        "timestamp": c_ts,
                        "open": c_item["open"],
                        "high": c_item["high"],
                        "low": c_item["low"],
                        "close": c_item["close"],
                        "volume": c_item["volume"],
                        "idx": idx_c
                    }
                    sig = isolated_strat.on_candle_close(b_eval, {})
                    if sig:
                        setup_name = sig.setup_details.get("setup_type", sig.side)
                        markers.append({
                            "time": c_item["timestamp"],
                            "position": "belowBar" if sig.side == "CE" else "aboveBar",
                            "color": "#00f2a9" if sig.side == "CE" else "#ff3860",
                            "shape": "arrowUp" if sig.side == "CE" else "arrowDown",
                            "text": f"🎯 AMD {setup_name[:8]}",
                            "type": f"STRAT_{sig.side}"
                        })
            except Exception as e:
                print(f"Error evaluating isolated strategy markers: {e}")

        return {"date": resolved_date, "today": today_str, "candles": candles, "markers": markers}

    except Exception as e:
        print(f"Error in get_candles: {e}", flush=True)
        return {"date": target_date or today_str, "today": today_str, "candles": [], "markers": []}


@app.get("/api/option_chain")
async def get_option_chain(date: Optional[str] = Query(None), underlying: str = Query("NIFTY")):
    """Returns option chain matrix with strike grid around ATM for the specified date or current spot."""
    try:
        from trading_engine.config import get_index_spec
    except ImportError:
        from config import get_index_spec

    spec = get_index_spec(underlying)
    fut_symbol = spec.get("kite_fut_prefix", "NIFTY") + "-I"
    spot = state.current_spot or (80000.0 if "SENSEX" in underlying.upper() else 22800.0)
    if date:
        target_date = date.strip()
        try:
            q = text("""
                SELECT close FROM minute_candles 
                WHERE (symbol = :fut OR symbol = :sym OR symbol = :sym50)
                  AND (timestamp AT TIME ZONE 'Asia/Kolkata')::date = :target_date
                ORDER BY timestamp DESC 
                LIMIT 1
            """)
            with state.db_engine.connect() as conn:
                row = conn.execute(q, {"fut": fut_symbol, "sym": underlying, "sym50": f"{underlying} 50", "target_date": target_date}).fetchone()
                if row and row[0]:
                    spot = float(row[0])
                else:
                    # If requested date has no candles yet, get previous close
                    q_prev = text("""
                        SELECT close FROM minute_candles 
                        WHERE (symbol = :fut OR symbol = :sym OR symbol = :sym50)
                        ORDER BY timestamp DESC 
                        LIMIT 1
                    """)
                    row_prev = conn.execute(q_prev, {"fut": fut_symbol, "sym": underlying, "sym50": f"{underlying} 50"}).fetchone()
                    if row_prev and row_prev[0]:
                        spot = float(row_prev[0])
        except Exception as e:
            print(f"Error querying spot for option chain: {e}")

    return build_option_chain_data(spot, underlying=underlying)


@app.get("/api/paper/trades")
async def get_paper_trades(mode: Optional[str] = Query(None), date: Optional[str] = Query(None)):
    """Returns executed paper trades history with Iceberg legs and itemized fees, filtered by date if provided."""
    if not state.live_paper_adapter.trade_history:
        state.load_paper_state()
    target_adapter = state.sim_paper_adapter if (mode == "simulation" or (mode is None and state.mode == "simulation")) else state.live_paper_adapter

    all_trades = list(reversed(target_adapter.trade_history))
    if date:
        date_str = date.strip()
        trades = [
            t for t in all_trades 
            if str(t.get("entry_time", "")).startswith(date_str) or str(t.get("exit_time", "")).startswith(date_str)
        ]
    else:
        trades = all_trades

    date_pnl = sum(float(t.get("net_pnl_inr", 0.0)) for t in trades)
    wins = sum(1 for t in trades if t.get("is_win", False))
    total_trades = len(trades)
    win_rate = round((wins / total_trades * 100), 1) if total_trades > 0 else 0.0

    return {
        "trades": trades,
        "capital": round(target_adapter.capital, 2),
        "initial_capital": round(state.cfg.initial_capital, 2),
        "active_position": target_adapter.active_position,
        "mode": "simulation" if target_adapter == state.sim_paper_adapter else "paper",
        "date_pnl": round(date_pnl, 2),
        "date_win_rate": win_rate,
        "date_trades_count": total_trades
    }


@app.post("/api/paper/order")
async def place_paper_order(payload: Dict[str, Any] = Body(...)):
    """Triggers an instantaneous Paper Order with Iceberg slicing."""
    action = payload.get("action", "ENTER")
    side = payload.get("side", state.prediction["direction"]).upper()

    if action == "ENTER":
        if state.mode != "simulation" and not is_market_open_now():
            raise HTTPException(
                status_code=400, 
                detail="Market is closed. Orders can only be placed during active market hours (09:15 - 15:30 IST) or in Simulation mode."
            )

        if not state.prediction.get("active") or not state.prediction.get("suggested_strike"):
            raise HTTPException(
                status_code=400,
                detail="No active trade signal at this time. Suggestion is not available."
            )

        if state.paper_adapter.active_position is not None:
            raise HTTPException(status_code=400, detail="A position is already active. Close it first.")

        pos = state.paper_adapter.open_position(
            symbol=state.cfg.symbol,
            side=side,
            price=state.current_spot,
            atr=state.current_atr,
            timestamp=datetime.now(),
            is_sar=False
        )
        if state.mode != "simulation":
            state.save_paper_state()
        await broadcast_state()
        return {"status": "success", "action": "ORDER_PLACED", "position": pos}

    elif action == "CLOSE":
        if state.paper_adapter.active_position is None:
            raise HTTPException(status_code=400, detail="No active position to close.")

        rec = state.paper_adapter.close_position(
            reason="MANUAL_SQUAREOFF",
            exit_price=state.current_spot,
            timestamp=datetime.now()
        )
        if state.mode != "simulation":
            state.save_paper_state()
        await broadcast_state()
        return {"status": "success", "action": "ORDER_CLOSED", "record": rec}


@app.post("/api/strategy/execute")
async def execute_strategy_order(payload: Dict[str, Any] = Body(...)):
    """Executes a detected institutional strategy setup (e.g. AMD Liquidity Sweep) on PaperAdapter."""
    idx = int(payload.get("index", 0))
    suggestions = state.strategy_detector.active_suggestions
    if not suggestions or idx < 0 or idx >= len(suggestions):
        raise HTTPException(status_code=400, detail="Strategy suggestion is no longer active or invalid index.")

    sig = suggestions[idx]
    # Close any active position to give institutional strategy trade priority
    if state.paper_adapter.active_position is not None:
        state.paper_adapter.close_position("STRATEGY_PRIORITY", state.current_spot, datetime.now())

    pos = state.paper_adapter.open_position(
        symbol=state.cfg.symbol,
        side=sig.side,
        price=state.current_spot,
        atr=state.current_atr,
        timestamp=datetime.now(),
        is_sar=False,
        custom_target=sig.target,
        custom_sl=sig.stop_loss,
        strategy_name=sig.strategy_name
    )
    if state.mode != "simulation":
        state.save_paper_state()
    await broadcast_state()
    return {"status": "success", "action": "STRATEGY_ORDER_PLACED", "position": pos}


# ── Contract Screen Trading Terminal Endpoints ──────────────────────────────

@app.get("/api/trade/state")
async def get_contract_trade_state(symbol: Optional[str] = None):
    """Returns current active position, day PnL, capital balance, and kill switch status."""
    if contract_engine.active_position:
        sym = symbol or contract_engine.active_position["symbol"]
        cache = get_all_live_prices()
        entry = cache.get(sym) or cache.get(sym.upper())
        if entry and entry.get("price"):
            contract_engine.update_price_tick(sym, float(entry["price"]))
    state = contract_engine.get_state()
    state["position"] = state.get("active_position")
    return state


@app.post("/api/trade/order")
async def place_contract_order(payload: Dict[str, Any] = Body(...)):
    """
    Places 1-click Market or Limit order on contract.
    Payload: { symbol, side, order_type, lots, limit_price, sl, target1, target2, trailing_mode, current_market_price }
    """
    symbol = payload.get("symbol", "")
    if not symbol:
        raise HTTPException(status_code=400, detail="Contract symbol is required.")
    
    side = payload.get("side", "BUY")
    order_type = payload.get("order_type", "MARKET")
    lots = int(payload.get("lots") or 1)
    limit_price = payload.get("limit_price")
    sl = payload.get("sl")
    target1 = payload.get("target1")
    target2 = payload.get("target2")
    trailing_mode = payload.get("trailing_mode", "be_lock")
    current_market_price = payload.get("current_market_price") or payload.get("price")

    res = contract_engine.place_order(
        symbol=symbol,
        side=side,
        order_type=order_type,
        lots=lots,
        limit_price=limit_price,
        sl=sl,
        target1=target1,
        target2=target2,
        trailing_mode=trailing_mode,
        current_market_price=current_market_price
    )
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("message", "Order failed."))
    return res


@app.post("/api/trade/exit")
async def exit_contract_position(payload: Dict[str, Any] = Body(default={})):
    """1-click Market Exit for the active position."""
    reason = payload.get("reason", "MANUAL_EXIT")
    exit_price = payload.get("exit_price")
    symbol = payload.get("symbol")
    res = contract_engine.close_position(reason=reason, exit_price=exit_price, symbol=symbol)
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("message", "Exit failed."))
    return res


@app.post("/api/trade/cancel")
async def cancel_contract_pending_orders(payload: Dict[str, Any] = Body(default={})):
    """Cancels pending limit orders."""
    order_id = payload.get("order_id")
    res = contract_engine.cancel_pending_order(order_id=order_id)
    return res


@app.post("/api/trade/modify")
async def modify_contract_levels(payload: Dict[str, Any] = Body(...)):
    """Modifies SL, Target, Limit price, or Trailing mode on the fly (e.g. from chart drag)."""
    res = contract_engine.modify_active_levels(
        symbol=payload.get("symbol"),
        sl=payload.get("sl"),
        target1=payload.get("target1"),
        target2=payload.get("target2"),
        limit_price=payload.get("limit_price"),
        trailing_mode=payload.get("trailing_mode")
    )
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("message", "Modification failed."))
    return res


@app.post("/api/trade/kill_switch")
async def trigger_contract_kill_switch():
    """Emergency Kill Switch: Flattens all positions, cancels orders, locks trading."""
    return contract_engine.trigger_kill_switch()


@app.post("/api/trade/kill_switch/unlock")
async def unlock_contract_kill_switch():
    """Unlocks the Kill Switch so normal trading can resume."""
    return contract_engine.unlock_kill_switch()


@app.post("/api/trade/mode")
async def set_contract_trade_mode(payload: Dict[str, Any] = Body(...)):
    """Switches trading mode ('paper', 'live', 'replay')."""
    mode = payload.get("mode", "paper")
    res = contract_engine.set_mode(mode)
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("message"))
    return res


@app.post("/api/trade/reset")
async def reset_contract_account(payload: Dict[str, Any] = Body(default={})):
    """Resets paper account balance to initial capital and clears logs."""
    capital = payload.get("capital", 100000.0)
    return contract_engine.reset_account(capital)


@app.post("/api/trade/tick")
async def update_contract_tick(payload: Dict[str, Any] = Body(...)):
    """Tick update hook to evaluate live fills, unrealized PnL, and trailing exits."""
    symbol = payload.get("symbol", "")
    price = float(payload.get("price", 0.0))
    atr = float(payload.get("atr", 2.5))
    if symbol and price > 0:
        fill_or_exit = contract_engine.update_price_tick(symbol, price, atr)
        return {"status": "success", "event": fill_or_exit, "state": contract_engine.get_state()}
    return {"status": "ignored"}


# ── Paper Trading Autonomous Endpoints ─────────────────────────────────────

@app.get("/api/paper/state")
async def get_paper_trading_state():
    """Returns current active paper trade, summary, and subtabs (total, monthly, today)."""
    return paper_daemon.get_full_state()


@app.post("/api/paper/exit")
async def exit_paper_trading_active_trade(payload: Dict[str, Any] = Body(default={})):
    """1-click Market Exit for the active paper trade."""
    trade_id = payload.get("trade_id")
    res = paper_daemon.force_exit(trade_id=trade_id)
    try:
        await broadcast_paper_full_state()
    except Exception:
        pass
    return res


@app.post("/api/paper/modify-target")
@app.post("/api/paper/modify")
async def modify_paper_trading_target(payload: Dict[str, Any] = Body(default={})):
    """Modifies Target and/or Stop Loss for the active paper position."""
    trade_id = payload.get("trade_id")
    target = payload.get("target") or payload.get("new_target")
    sl = payload.get("sl") or payload.get("new_sl")
    entry_price = payload.get("entry_price") or payload.get("new_entry_price") or payload.get("entry_rate")
    res = paper_daemon.modify_active_trade(trade_id=trade_id, new_target=target, new_sl=sl, new_entry_price=entry_price)
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("message", "Modification failed."))
    try:
        await broadcast_paper_full_state()
    except Exception:
        pass
    return res


@app.post("/api/paper/trade/edit")
async def edit_paper_closed_trade(payload: Dict[str, Any] = Body(default={})):
    """Edits a closed paper trade (entry/exit time, prices, charges, reason)."""
    trade_id = payload.get("trade_id") or payload.get("id")
    res = paper_daemon.edit_closed_trade(trade_id=trade_id, updates=payload)
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("message", "Edit failed."))
    try:
        await broadcast_paper_full_state()
    except Exception:
        pass
    return res


@app.get("/api/paper/config")
async def get_paper_trading_config():
    """Returns paper trading configuration (strategy, capital, blocked slots, trades/day)."""
    return paper_daemon.get_config()


@app.post("/api/paper/config")
async def update_paper_trading_config(payload: Dict[str, Any] = Body(...)):
    """Updates paper trading parameters from cogwheel modal."""
    res = paper_daemon.update_config(payload)
    try:
        if "enabled_indices" in payload or ("segment_configs" in payload and "enabled_indices" in (payload.get("segment_configs") or {}).get("index", {})):
            live_daemon.enabled_indices = list(getattr(paper_daemon, "enabled_indices", ["NIFTY", "SENSEX"]))
            live_daemon._save_state()
    except Exception:
        pass
    try:
        await broadcast_paper_full_state()
    except Exception:
        pass
    return res


@app.get("/api/paper/funds")
async def get_paper_funds():
    """Returns immutable paper trading fund ledger & per-segment Capital Gain/Loss summary."""
    return paper_daemon.get_fund_summary()


@app.post("/api/paper/funds")
async def adjust_paper_funds(payload: Dict[str, Any] = Body(...)):
    """Records an immutable Add Fund / Withdraw Fund transaction for Paper Trading."""
    try:
        res = paper_daemon.adjust_funds(
            segment=str(payload.get("segment", "index")),
            action=str(payload.get("action", "")),
            amount=float(payload.get("amount", 0.0)),
            note=str(payload.get("note", "")),
        )
        try:
            await broadcast_paper_full_state()
        except Exception:
            pass
        return {"status": "ok", **res}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/paper/reset")
async def reset_paper_trading_account(payload: Dict[str, Any] = Body(default={})):
    """Resets paper account balance to initial capital and clears logs with segregated 3-segment funds."""
    eq_cap = float(payload.get("equity_capital", payload.get("stock_capital", payload.get("capital", 20000.0))))
    comm_cap = float(payload.get("commodity_capital", payload.get("crude_capital", 50000.0)))
    gold_cap = float(payload.get("gold_capital", 50000.0))
    paper_daemon.reset_state(equity_capital=eq_cap, commodity_capital=comm_cap, gold_capital=gold_cap)
    try:
        await broadcast_paper_full_state()
    except Exception:
        pass
    return paper_daemon.get_full_state()


@app.post("/api/paper/reset-pause")
async def reset_paper_pause(payload: Dict[str, Any] = Body(default={})):
    """Resets the dynamic cooling pause and consecutive loss streak."""
    segment = payload.get("segment", "all")
    res = paper_daemon.reset_pause(segment=segment)
    try:
        await broadcast_paper_full_state()
    except Exception:
        pass
    return {"status": "success", "result": res, "state": paper_daemon.get_full_state()}


@app.get("/api/paper/candles")
async def get_paper_candles(
    symbol: Optional[str] = Query("NIFTY"),
    contract: Optional[str] = Query(None),
    date: Optional[str] = Query(None)
):
    """
    Returns 1-minute intraday candlestick data for a paper trade.
    Prioritizes:
    1. Real-time in-memory bars and forming candles from PaperTradeDaemon (<1ms).
    2. Actual contract-level candles via fetch_contract_candles (for option strikes).
    3. Historical session archive CSVs (CRUDEOIL / NIFTY50) or database minute_candles.
    """
    req_symbol = (symbol or "").strip()
    req_contract = (contract or "").strip()
    combined_str = f"{req_symbol} {req_contract}".upper()

    if "CRUDE" in combined_str:
        canon = "CRUDEOIL"
    elif "NATURALGAS" in combined_str or "NATGAS" in combined_str:
        canon = "NATURALGAS"
    elif "GOLD" in combined_str:
        canon = "GOLD"
    elif "BANKNIFTY" in combined_str:
        canon = "BANKNIFTY"
    elif "SENSEX" in combined_str:
        canon = "SENSEX"
    else:
        canon = "NIFTY"

    today_str = get_today_str()
    session_date = getattr(paper_daemon, "session_date", today_str) or today_str
    target_date = (date or "").strip()
    if not target_date or target_date.lower() == "today":
        target_date = session_date

    # 1. If an option contract is requested for index options (NIFTY/BANKNIFTY/SENSEX), try fetch_contract_candles
    is_index = canon in ("NIFTY", "BANKNIFTY", "SENSEX")
    contract_id = req_contract if (("CE" in req_contract.upper() or "PE" in req_contract.upper()) and any(c.isdigit() for c in req_contract)) else req_symbol
    if is_index and ("CE" in contract_id.upper() or "PE" in contract_id.upper()) and any(c.isdigit() for c in contract_id):
        try:
            c_res = await asyncio.wait_for(
                asyncio.to_thread(fetch_contract_candles, contract_id, target_date, state.db_engine),
                timeout=1.5
            )
            if c_res and c_res.get("candles") and len(c_res["candles"]) > 0:
                return {
                    "symbol": canon,
                    "contract": contract_id,
                    "date": target_date,
                    "num_candles": len(c_res["candles"]),
                    "candles": c_res["candles"],
                    "source": "contract_candles",
                    "is_spot": False
                }
        except Exception as ex:
            logger.debug(f"contract_candles lookup skipped: {ex}")

    # 2. Check in-memory bars from PaperTradeDaemon for current session
    is_current_session = (target_date == session_date or target_date == today_str)
    if is_current_session:
        daemon_bars = paper_daemon.bar_history.get(canon) or paper_daemon.bar_history.get(req_symbol) or []
        if not daemon_bars and canon == "NIFTY":
            daemon_bars = paper_daemon.bar_history.get("NIFTY 50") or paper_daemon.bar_history.get("NIFTY-I") or []

        bars = []
        for b in daemon_bars:
            ts_str = str(b.get("timestamp", ""))
            if " " in ts_str:
                time_str = ts_str.split(" ")[1][:5]
            elif "T" in ts_str:
                time_str = ts_str.split("T")[1][:5]
            else:
                time_str = ts_str[:5]

            bars.append({
                "time": time_str,
                "timestamp": ts_str,
                "open": round(float(b.get("open", 0.0)), 2),
                "high": round(float(b.get("high", 0.0)), 2),
                "low": round(float(b.get("low", 0.0)), 2),
                "close": round(float(b.get("close", 0.0)), 2),
                "volume": int(b.get("volume", 0) or 0)
            })

        # Add forming bar if live
        forming = paper_daemon.forming_bars.get(canon) or paper_daemon.forming_bars.get(req_symbol)
        if forming and float(forming.get("close", 0.0)) > 0:
            f_time = str(forming.get("time", ""))
            if " " in f_time:
                f_time = f_time.split(" ")[1][:5]
            elif "T" in f_time:
                f_time = f_time.split("T")[1][:5]
            else:
                f_time = f_time[:5]

            if not bars or bars[-1]["time"] != f_time:
                bars.append({
                    "time": f_time,
                    "timestamp": forming.get("timestamp", f"{target_date} {f_time}:00"),
                    "open": round(float(forming.get("open", 0.0)), 2),
                    "high": round(float(forming.get("high", 0.0)), 2),
                    "low": round(float(forming.get("low", 0.0)), 2),
                    "close": round(float(forming.get("close", 0.0)), 2),
                    "volume": int(forming.get("volume", 0) or 0)
                })

        if len(bars) > 0:
            return {
                "symbol": canon,
                "contract": req_contract or canon,
                "date": target_date,
                "num_candles": len(bars),
                "candles": bars,
                "source": "paper_daemon_memory"
            }

    # 3. CRUDEOIL Unified Loader (TimescaleDB tick_data + Last 3 Days CSV + 3-Year Archive)
    if canon == "CRUDEOIL":
        try:
            from trading_engine.backtest_engine.ai_trader_engine import AITraderBacktestEngine
            df_cr = await asyncio.to_thread(AITraderBacktestEngine.load_crude_candles, target_date, target_date, 0)
            if not df_cr.empty:
                day_cr = df_cr[df_cr["datetime"].astype(str).str.startswith(target_date)]
                if not day_cr.empty:
                    cr_bars = []
                    for _, r in day_cr.iterrows():
                        ts = str(r["datetime"])
                        t_str = ts.split(" ")[1][:5] if " " in ts else ts[:5]
                        cr_bars.append({
                            "time": t_str,
                            "timestamp": ts,
                            "open": round(float(r["open"]), 2),
                            "high": round(float(r["high"]), 2),
                            "low": round(float(r["low"]), 2),
                            "close": round(float(r["close"]), 2),
                            "volume": int(r.get("volume", 0) or 0)
                        })
                    return {
                        "symbol": canon,
                        "contract": req_contract or canon,
                        "date": target_date,
                        "num_candles": len(cr_bars),
                        "candles": cr_bars,
                        "source": "crude_unified_loader"
                    }
        except Exception as ce:
            logger.debug(f"CRUDE unified candle loader fallback: {ce}")

    # 4. Fallback to Historical Archive CSVs
    csv_file = None
    if canon == "CRUDEOIL":
        csv_file = PROJECT_ROOT / "data" / "historical" / "CRUDEOIL_1min_3years.csv"
    elif canon == "NIFTY":
        csv_file = PROJECT_ROOT / "data" / "historical" / "NIFTY50_1min_3years.csv"

    if csv_file and csv_file.exists():
        def _read_historical_csv(path: Path, req_d: str) -> List[Dict[str, Any]]:
            import pandas as pd
            res_candles = []
            try:
                df = pd.read_csv(path)
                col = "datetime" if "datetime" in df.columns else ("timestamp" if "timestamp" in df.columns else df.columns[0])
                df[col] = df[col].astype(str)
                mask = df[col].str.startswith(req_d)
                df_day = df[mask]
                if df_day.empty:
                    # Fallback to the latest session in the archive
                    last_val = df[col].dropna().iloc[-1]
                    last_d = last_val[:10]
                    df_day = df[df[col].str.startswith(last_d)]
                
                for _, r in df_day.iterrows():
                    ts = str(r[col])
                    t_str = ts.split(" ")[1][:5] if " " in ts else ts[:5]
                    res_candles.append({
                        "time": t_str,
                        "timestamp": ts,
                        "open": round(float(r["open"]), 2),
                        "high": round(float(r["high"]), 2),
                        "low": round(float(r["low"]), 2),
                        "close": round(float(r["close"]), 2),
                        "volume": int(r.get("volume", 0) or 0)
                    })
            except Exception as e:
                logger.debug(f"Historical CSV parse error: {e}")
            return res_candles

        csv_candles = await asyncio.to_thread(_read_historical_csv, csv_file, target_date)
        if csv_candles:
            return {
                "symbol": canon,
                "contract": req_contract or canon,
                "date": target_date,
                "num_candles": len(csv_candles),
                "candles": csv_candles,
                "source": "historical_csv"
            }

    # 4. Fallback to empty response
    return {
        "symbol": canon,
        "contract": req_contract or canon,
        "date": target_date,
        "num_candles": 0,
        "candles": [],
        "source": "empty"
    }


_paper_websockets: List[WebSocket] = []

def register_paper_client(ws: WebSocket):
    if ws not in _paper_websockets:
        _paper_websockets.append(ws)

def unregister_paper_client(ws: WebSocket):
    if ws in _paper_websockets:
        try:
            _paper_websockets.remove(ws)
        except ValueError:
            pass

async def _broadcast_paper_tick(packet: Dict[str, Any]):
    if not _paper_websockets:
        return
    dead = []
    for ws in list(_paper_websockets):
        try:
            await asyncio.wait_for(ws.send_json(packet), timeout=0.15)
        except Exception:
            dead.append(ws)
    for ws in dead:
        unregister_paper_client(ws)

async def broadcast_paper_full_state():
    """Broadcasts full paper trading state packet to all connected /ws/paper clients."""
    if not _paper_websockets:
        return
    packet = {
        "type": "PAPER_FULL_STATE",
        "state": paper_daemon.get_full_state()
    }
    await _broadcast_paper_tick(packet)

@app.websocket("/ws/paper")
async def paper_websocket_endpoint(ws: WebSocket):
    token = ws.cookies.get("quant_session") or ws.query_params.get("token")
    if not validate_session(token):
        await ws.close(code=4401, reason="2FA Required")
        return
    await ws.accept()
    register_paper_client(ws)
    try:
        init_state = paper_daemon.get_full_state()
        await ws.send_json({"type": "PAPER_INIT", "state": init_state})
        while True:
            msg = await ws.receive_text()
            data = json.loads(msg)
            if data.get("type") == "PING":
                await ws.send_json({"type": "PONG"})
    except WebSocketDisconnect:
        unregister_paper_client(ws)
    except Exception:
        unregister_paper_client(ws)


# ── Dashboard Performance Calendar & Heatmap API (with Immutable Past-Day Cache) ──
_PAST_DAILY_PNL_CACHE: Dict[str, Dict[str, Any]] = {}

@app.get("/api/dashboard/calendar")
async def get_dashboard_calendar(source: str = "live", year: Optional[int] = None):
    """
    Returns aggregated daily P&L and metrics for the Dashboard Calendar & Heatmap views.
    Older data (< today) is permanently cached in memory to ensure fast responses and zero server load.
    Only data from 2026-11-17 onward is considered.
    Includes rich analytics: cumulative equity curve, daily breakdown, segment stats, and trade outcomes.
    """
    today_str = datetime.now().strftime("%Y-%m-%d")
    req_year = year or datetime.now().year
    min_date = "2026-11-17"

    days_data: Dict[str, Dict[str, Any]] = {}
    cached_hits = 0

    if source.lower() == "paper":
        raw_trades = list(paper_daemon.trade_history)
    else:
        # Live trades from daemon
        raw_trades = list(live_trade_daemon.trade_history)

    # Filter strictly >= 2026-11-17 and requested year
    filtered_trades = []
    for t in raw_trades:
        d = t.get("date") or (t.get("entry_time") or today_str)[:10]
        if d >= min_date and d.startswith(str(req_year)):
            filtered_trades.append(t)

    # Group trades by date
    trades_by_date: Dict[str, List[Dict[str, Any]]] = {}
    for t in filtered_trades:
        d = t.get("date") or (t.get("entry_time") or today_str)[:10]
        trades_by_date.setdefault(d, []).append(t)

    for d_str in sorted(trades_by_date.keys()):
        cache_key = f"{source}_{d_str}"
        # Check cache for past dates
        if d_str < today_str and cache_key in _PAST_DAILY_PNL_CACHE:
            days_data[d_str] = _PAST_DAILY_PNL_CACHE[cache_key]
            cached_hits += 1
            continue

        day_trades = trades_by_date[d_str]
        day_net = round(sum(float(t.get("net", 0.0) or t.get("net_pnl", 0.0) or t.get("pnl", 0.0) or 0.0) for t in day_trades), 2)
        day_gross = round(sum(float(t.get("gross", 0.0) or t.get("gross_pnl", 0.0) or 0.0) for t in day_trades), 2)
        day_charges = round(sum(float(t.get("charges", 0.0) or t.get("total_charges", 0.0) or 0.0) for t in day_trades), 2)
        wins = sum(1 for t in day_trades if float(t.get("net", 0.0) or t.get("net_pnl", 0.0) or t.get("pnl", 0.0) or 0.0) > 0)
        losses = sum(1 for t in day_trades if float(t.get("net", 0.0) or t.get("net_pnl", 0.0) or t.get("pnl", 0.0) or 0.0) < 0)
        cnt = len(day_trades)
        wr = round((wins / cnt) * 100.0, 1) if cnt > 0 else 0.0

        day_agg = {
            "date": d_str,
            "net": day_net,
            "gross": day_gross,
            "charges": day_charges,
            "trades": cnt,
            "wins": wins,
            "losses": losses,
            "win_rate": wr
        }

        # Cache past dates permanently
        if d_str < today_str:
            _PAST_DAILY_PNL_CACHE[cache_key] = day_agg

        days_data[d_str] = day_agg

    tot_net = round(sum(v["net"] for v in days_data.values()), 2)
    tot_gross = round(sum(v["gross"] for v in days_data.values()), 2)
    tot_charges = round(sum(v["charges"] for v in days_data.values()), 2)
    tot_trades = sum(v["trades"] for v in days_data.values())
    tot_wins = sum(v["wins"] for v in days_data.values())
    tot_losses = sum(v["losses"] for v in days_data.values())
    tot_wr = round((tot_wins / tot_trades) * 100.0, 1) if tot_trades > 0 else 0.0

    # Calculate Profit Factor
    gross_win_sum = sum(v["gross"] for v in days_data.values() if v["gross"] > 0)
    gross_loss_sum = abs(sum(v["gross"] for v in days_data.values() if v["gross"] < 0))
    profit_factor = round(gross_win_sum / gross_loss_sum, 2) if gross_loss_sum > 0 else (99.0 if tot_wins > 0 else 0.0)

    # Cumulative equity curve
    equity_curve = []
    cum = 0.0
    for d_str in sorted(days_data.keys()):
        cum = round(cum + days_data[d_str]["net"], 2)
        equity_curve.append({
            "date": d_str,
            "daily_pnl": days_data[d_str]["net"],
            "cumulative_pnl": cum
        })

    # Segment breakdown
    segment_map: Dict[str, Dict[str, Any]] = {}
    for t in filtered_trades:
        sym = (t.get("symbol") or "NIFTY").upper()
        if "CRUDE" in sym:
            seg = "CRUDEOIL"
        elif "BANK" in sym:
            seg = "BANKNIFTY"
        elif "SENSEX" in sym or "BSESEN" in sym:
            seg = "SENSEX"
        elif "GOLD" in sym:
            seg = "GOLD"
        else:
            seg = "NIFTY"

        if seg not in segment_map:
            segment_map[seg] = {"trades": 0, "net": 0.0, "wins": 0}
        net_val = float(t.get("net", 0.0) or t.get("net_pnl", 0.0) or t.get("pnl", 0.0) or 0.0)
        segment_map[seg]["trades"] += 1
        segment_map[seg]["net"] = round(segment_map[seg]["net"] + net_val, 2)
        if net_val > 0:
            segment_map[seg]["wins"] += 1

    # Outcome breakdown
    outcome_map = {"TARGET": 0, "TRAILING_SL": 0, "STOP_LOSS": 0, "OTHER": 0}
    for t in filtered_trades:
        r = (t.get("reason") or t.get("exit_reason") or "").upper()
        if "TARGET" in r:
            outcome_map["TARGET"] += 1
        elif "TRAILING" in r or "TRAIL" in r:
            outcome_map["TRAILING_SL"] += 1
        elif "STOP" in r or "SL" in r:
            outcome_map["STOP_LOSS"] += 1
        else:
            outcome_map["OTHER"] += 1

    # Normalized sorted trades list (newest first)
    sorted_trades = []
    for t in sorted(filtered_trades, key=lambda x: f"{x.get('date', '')} {x.get('entry_time', '')}", reverse=True):
        sorted_trades.append({
            "id": t.get("id") or t.get("trade_id") or "",
            "date": t.get("date") or (t.get("entry_time", "")[:10]),
            "entry_time": t.get("entry_time") or "--",
            "exit_time": t.get("exit_time") or "--",
            "symbol": t.get("symbol") or "NIFTY",
            "contract": t.get("contract") or t.get("symbol") or "NIFTY ATM",
            "trend": (t.get("trend") or ("BEARISH" if "PE" in str(t.get("contract", "")) else "BULLISH")).upper(),
            "strategy": t.get("strategy") or "Dual XGBoost + Macro",
            "entry_price": float(t.get("entry_price") or t.get("entry_rate") or 0.0),
            "exit_price": float(t.get("exit_price") or t.get("exit_rate") or 0.0),
            "points": float(t.get("points") or t.get("points_gained") or 0.0),
            "lots": int(t.get("lots") or 1),
            "units": int(t.get("units") or t.get("quantity") or 65),
            "gross": float(t.get("gross") or t.get("gross_pnl") or 0.0),
            "charges": float(t.get("charges") or t.get("total_charges") or 0.0),
            "net": float(t.get("net") or t.get("net_pnl") or 0.0),
            "reason": t.get("reason") or t.get("exit_reason") or "TARGET"
        })



    return {
        "status": "ok",
        "source": source.lower(),
        "today": today_str,
        "year": req_year,
        "min_date": min_date,
        "total_pnl": tot_net,
        "total_gross": tot_gross,
        "total_charges": tot_charges,
        "total_trades": tot_trades,
        "wins": tot_wins,
        "losses": tot_losses,
        "win_rate": tot_wr,
        "profit_factor": profit_factor,
        "days": days_data,
        "equity_curve": equity_curve,
        "segment_breakdown": segment_map,
        "outcome_breakdown": outcome_map,
        "trades": sorted_trades,
        "cached_past_days": cached_hits
    }


@app.get("/api/dashboard/trades")
async def get_dashboard_trades(source: str = "live", date: Optional[str] = None):
    """Returns granular closed trades list for Dashboard table, starting strictly from 2026-11-17."""
    cal_res = await get_dashboard_calendar(source=source)
    trades = cal_res.get("trades", [])
    if date:
        trades = [t for t in trades if t.get("date") == date.strip()]
    return {
        "status": "ok",
        "source": source.lower(),
        "date_filter": date or "all",
        "total_trades": len(trades),
        "trades": trades
    }


# ── Screener & Gemini AI Stock Analysis Endpoints ─────────────────────────

# Known NSE F&O Securities in Ban Period (Open Interest exceeds 95% of MWPL)
_ACTIVE_FO_BAN_LIST = {
    "HINDCOPPER", "GNFC", "MANAPPURAM", "BALRAMCHIN", "PEL", "DELTACORP",
    "CANFINHOME", "BIOCON", "RBLBANK", "BANDHANBNK", "NATIONALUM"
}

# Distressed / Non-Compliant Z-Group Equities (BSE Group Z / NSE Series BZ, BE, SZ, T2T)
_Z_GROUP_STOCKS = {
    "RCOM", "GTLINFRA", "JAIPRAKASH", "UNITECH", "VIJIFIN", "ROLLT",
    "SINTEX", "HDIL", "SEPC", "BALLARPUR", "IVRCLINFRA", "JPINFRATEC"
}

def is_stock_in_fo_ban(symbol: str, stock_data: Optional[Dict[str, Any]] = None) -> bool:
    """
    Returns True if stock is currently banned from fresh F&O positions by NSE
    (Open Interest exceeds 95% of Market Wide Position Limit - MWPL).
    """
    sym = (symbol or "").upper().strip()
    if sym in _ACTIVE_FO_BAN_LIST:
        return True
    if stock_data:
        if stock_data.get("is_fo_ban") is True:
            return True
        if float(stock_data.get("mwpl_percent", 0.0)) >= 95.0:
            return True
    return False


def is_stock_in_z_group(symbol: str, stock_data: Optional[Dict[str, Any]] = None) -> bool:
    """
    Returns True if stock belongs to BSE Group Z or NSE Series BZ/BE/SZ/Z
    (Companies non-compliant with listing regulations, trade-to-trade 100% margin, zero F&O).
    """
    sym = (symbol or "").upper().strip()
    if sym in _Z_GROUP_STOCKS:
        return True
    if stock_data:
        if stock_data.get("is_z_group") is True:
            return True
        grp = str(stock_data.get("listing_group") or stock_data.get("group") or "").upper().strip()
        series = str(stock_data.get("series") or "").upper().strip()
        if grp == "Z" or series in ("Z", "BZ", "BE", "SZ", "IL"):
            return True
    return False


_SCREENER_UNIVERSE = [
    # ── Budget F&O Tier (Under ₹250) ──────────────────────────────────────────
    {
        "symbol": "TATASTEEL",
        "name": "Tata Steel Ltd",
        "sector": "Metal",
        "price_tier": "under250",
        "fno_lot_size": 5500,
        "ltp": 154.20,
        "change_pct": 0.45,
        "volume_surge": 0.42,
        "rsi": 58.2,
        "ema_status": "EMA 9 > 21 > 50 Bullish Alignment",
        "buyer_strength": 75,
        "pre_breakout_setup": "Bollinger Squeeze (3D) + Volume Dry-Up",
        "pivot_resistance": 156.00,
        "dist_to_pivot": "-1.1%",
        "recommended_call": "155 CE @ ₹3.80",
        "option_lot_margin": "₹20,900",
        "signal": "PRE-BREAKOUT BUY",
        "ai_confidence": 93,
        "possibility_score": 93,
        "news_catalyst": "European steel spread expansion + FII block deal accumulation.",
        "gemini_thesis": "Severe volatility compression inside Keltner channel with volume dry-up to 0.42x on dips. Consolidating 1.1% below ₹156 multi-week resistance; primed for an explosive expansion."
    },
    {
        "symbol": "PNB",
        "name": "Punjab National Bank",
        "sector": "Banking",
        "price_tier": "under250",
        "fno_lot_size": 8000,
        "ltp": 106.40,
        "change_pct": 0.60,
        "volume_surge": 0.48,
        "rsi": 57.5,
        "ema_status": "EMA 9 > 21 Bullish Golden Cross",
        "buyer_strength": 72,
        "pre_breakout_setup": "Ascending Base Coil (Higher Lows)",
        "pivot_resistance": 108.50,
        "dist_to_pivot": "-1.9%",
        "recommended_call": "107.5 CE @ ₹2.65",
        "option_lot_margin": "₹21,200",
        "signal": "PRE-BREAKOUT BUY",
        "ai_confidence": 91,
        "possibility_score": 91,
        "news_catalyst": "Credit growth accelerates 16.5% YoY; gross NPA ratio declines to 5-year low.",
        "gemini_thesis": "Quiet institutional accumulation above ₹105 support with ascending higher lows. Downward volume dried up significantly prior to the ₹108.50 ceiling test."
    },
    {
        "symbol": "CANBK",
        "name": "Canara Bank",
        "sector": "Banking",
        "price_tier": "under250",
        "fno_lot_size": 6750,
        "ltp": 102.80,
        "change_pct": 0.35,
        "volume_surge": 0.39,
        "rsi": 56.4,
        "ema_status": "EMA 9 > 21 Bullish Alignment",
        "buyer_strength": 70,
        "pre_breakout_setup": "Volume Dry-Up (-61%) Near Resistance",
        "pivot_resistance": 104.50,
        "dist_to_pivot": "-1.6%",
        "recommended_call": "105 CE @ ₹2.40",
        "option_lot_margin": "₹16,200",
        "signal": "ACCUMULATE",
        "ai_confidence": 89,
        "possibility_score": 89,
        "news_catalyst": "PSU banking sector re-rating + FPI net buying under SEBI shareholding disclosures.",
        "gemini_thesis": "Low volatility accumulation pattern with seller depletion. POC firmly established at ₹101.80 offering solid downside cushion."
    },
    {
        "symbol": "BHEL",
        "name": "Bharat Heavy Electricals Ltd",
        "sector": "Infrastructure",
        "price_tier": "under250",
        "fno_lot_size": 5250,
        "ltp": 228.50,
        "change_pct": 0.80,
        "volume_surge": 0.52,
        "rsi": 61.2,
        "ema_status": "Supertrend Bullish Flip",
        "buyer_strength": 78,
        "pre_breakout_setup": "Cup & Handle Handle Squeeze",
        "pivot_resistance": 232.00,
        "dist_to_pivot": "-1.5%",
        "recommended_call": "230 CE @ ₹5.80",
        "option_lot_margin": "₹30,450",
        "signal": "STRONG BUY",
        "ai_confidence": 94,
        "possibility_score": 94,
        "news_catalyst": "L1 bidder status for ₹4,000 Cr NTPC thermal power equipment supply contract.",
        "gemini_thesis": "Classic Cup & Handle handle compression with tight daily ranges. Order book visibility at all-time high provides strong catalyst for breakout above ₹232."
    },
    {
        "symbol": "SAIL",
        "name": "Steel Authority of India Ltd",
        "sector": "Metal",
        "price_tier": "under250",
        "fno_lot_size": 8000,
        "ltp": 119.60,
        "change_pct": 0.25,
        "volume_surge": 0.38,
        "rsi": 55.8,
        "ema_status": "Golden Cross Alignment",
        "buyer_strength": 68,
        "pre_breakout_setup": "Bollinger Squeeze (4D) Consolidation",
        "pivot_resistance": 121.50,
        "dist_to_pivot": "-1.5%",
        "recommended_call": "120 CE @ ₹3.10",
        "option_lot_margin": "₹24,800",
        "signal": "ACCUMULATE",
        "ai_confidence": 88,
        "possibility_score": 88,
        "news_catalyst": "Debottlenecking capex approved by board; infrastructure steel consumption rising.",
        "gemini_thesis": "Four consecutive days of Bollinger Band squeeze inside Keltner band. Energy coiling tightly between ₹118 and ₹121."
    },
    {
        "symbol": "ONGC",
        "name": "Oil & Natural Gas Corp Ltd",
        "sector": "Energy",
        "price_tier": "under250",
        "fno_lot_size": 3850,
        "ltp": 248.80,
        "change_pct": 0.50,
        "volume_surge": 0.45,
        "rsi": 57.0,
        "ema_status": "EMA 9 > 21 > 50 Bullish",
        "buyer_strength": 71,
        "pre_breakout_setup": "Pre-Breakout Contraction Base",
        "pivot_resistance": 252.00,
        "dist_to_pivot": "-1.2%",
        "recommended_call": "250 CE @ ₹5.20",
        "option_lot_margin": "₹20,020",
        "signal": "PRE-BREAKOUT BUY",
        "ai_confidence": 90,
        "possibility_score": 90,
        "news_catalyst": "Crude oil realization steady at $74/bbl; KG basin production ramping up.",
        "gemini_thesis": "Higher lows formation along the rising 21 EMA. Low volume absorption at ₹247 suggests institutional buyers are readying for ₹252 push."
    },

    # ── Mid F&O Tier (₹250 - ₹500) ─────────────────────────────────────────────
    {
        "symbol": "BEL",
        "name": "Bharat Electronics Ltd",
        "sector": "Infrastructure",
        "price_tier": "250to500",
        "fno_lot_size": 2850,
        "ltp": 292.40,
        "change_pct": 0.95,
        "volume_surge": 0.55,
        "rsi": 63.5,
        "ema_status": "EMA 9 > 21 > 50 Bullish Alignment",
        "buyer_strength": 80,
        "pre_breakout_setup": "Multi-Week VCP Contraction",
        "pivot_resistance": 296.00,
        "dist_to_pivot": "-1.2%",
        "recommended_call": "295 CE @ ₹6.50",
        "option_lot_margin": "₹18,525",
        "signal": "STRONG BUY",
        "ai_confidence": 95,
        "possibility_score": 95,
        "news_catalyst": "Defense Ministry orders cross ₹76,000 Cr milestone with strong execution timeline.",
        "gemini_thesis": "Exceptional Volatility Contraction Pattern (VCP) with 3 progressively tighter contractions. Volume contracted on pullbacks; poised for multi-month high breakout above ₹296."
    },
    {
        "symbol": "ITC",
        "name": "ITC Ltd",
        "sector": "FMCG",
        "price_tier": "250to500",
        "fno_lot_size": 1600,
        "ltp": 482.40,
        "change_pct": 0.30,
        "volume_surge": 0.40,
        "rsi": 56.4,
        "ema_status": "Base Reversal Pattern",
        "buyer_strength": 68,
        "pre_breakout_setup": "Base Reversal Compression",
        "pivot_resistance": 486.00,
        "dist_to_pivot": "-0.7%",
        "recommended_call": "485 CE @ ₹7.40",
        "option_lot_margin": "₹11,840",
        "signal": "ACCUMULATE",
        "ai_confidence": 87,
        "possibility_score": 87,
        "news_catalyst": "Hotels demerger regulatory approvals in final stage; stable tax policy outlook.",
        "gemini_thesis": "Tight double bottom compression at ₹478 with lower shadow rejections. Resting 0.7% below ₹486 neckline."
    },
    {
        "symbol": "PFC",
        "name": "Power Finance Corporation Ltd",
        "sector": "Banking",
        "price_tier": "250to500",
        "fno_lot_size": 1300,
        "ltp": 464.20,
        "change_pct": 0.85,
        "volume_surge": 0.50,
        "rsi": 60.8,
        "ema_status": "EMA 9 > 21 Bullish",
        "buyer_strength": 74,
        "pre_breakout_setup": "Ascending Triangle Squeeze",
        "pivot_resistance": 470.00,
        "dist_to_pivot": "-1.2%",
        "recommended_call": "470 CE @ ₹9.80",
        "option_lot_margin": "₹12,740",
        "signal": "STRONG BUY",
        "ai_confidence": 92,
        "possibility_score": 92,
        "news_catalyst": "Renewable energy loan disbursements jump 28% YoY; net NPAs drop to lowest in decade.",
        "gemini_thesis": "Ascending triangle pattern with rising trendline support. Resistance at ₹470 tested three times with decreasing sell volume."
    },

    # ── Large-Cap F&O Tier (> ₹500) ───────────────────────────────────────────
    {
        "symbol": "TATAMOTORS",
        "name": "Tata Motors Ltd",
        "sector": "Auto",
        "price_tier": "above500",
        "fno_lot_size": 550,
        "ltp": 812.50,
        "change_pct": 0.90,
        "volume_surge": 0.58,
        "rsi": 64.2,
        "ema_status": "Supertrend Bullish Flip",
        "buyer_strength": 81,
        "pre_breakout_setup": "Consolidation Coil Breakout",
        "pivot_resistance": 820.00,
        "dist_to_pivot": "-0.9%",
        "recommended_call": "820 CE @ ₹14.50",
        "option_lot_margin": "₹7,975",
        "signal": "STRONG BUY",
        "ai_confidence": 96,
        "possibility_score": 96,
        "news_catalyst": "JLR free cash flow forecast upgraded; commercial vehicle fleet renewal contracts.",
        "gemini_thesis": "Multi-week accumulation coil resting right at ₹812 with higher lows. Institutional buy orders absorbing all available limit offers at resistance."
    },
    {
        "symbol": "SBIN",
        "name": "State Bank of India",
        "sector": "Banking",
        "price_tier": "above500",
        "fno_lot_size": 750,
        "ltp": 845.80,
        "change_pct": 0.40,
        "volume_surge": 0.46,
        "rsi": 61.5,
        "ema_status": "EMA 9 > 21 > 50 Bullish Alignment",
        "buyer_strength": 73,
        "pre_breakout_setup": "Channel Resistance Pre-Breakout",
        "pivot_resistance": 852.00,
        "dist_to_pivot": "-0.7%",
        "recommended_call": "850 CE @ ₹13.20",
        "option_lot_margin": "₹9,900",
        "signal": "PRE-BREAKOUT BUY",
        "ai_confidence": 91,
        "possibility_score": 91,
        "news_catalyst": "Retail loan book expands 15.2%; return on equity crosses 19% threshold.",
        "gemini_thesis": "Quiet consolidation tightly pinned under ₹852. Negative volume dried up to 46% of 20-day average."
    },
    {
        "symbol": "ICICIBANK",
        "name": "ICICI Bank Ltd",
        "sector": "Banking",
        "price_tier": "above500",
        "fno_lot_size": 700,
        "ltp": 1294.60,
        "change_pct": 0.65,
        "volume_surge": 0.52,
        "rsi": 65.0,
        "ema_status": "Strong Bullish Expansion",
        "buyer_strength": 78,
        "pre_breakout_setup": "ORB Pre-Breakout Coil",
        "pivot_resistance": 1305.00,
        "dist_to_pivot": "-0.8%",
        "recommended_call": "1300 CE @ ₹19.50",
        "option_lot_margin": "₹13,650",
        "signal": "STRONG BUY",
        "ai_confidence": 95,
        "possibility_score": 95,
        "news_catalyst": "Net interest margins exceed consensus forecasts; foreign institutions net buyers.",
        "gemini_thesis": "Clean pre-breakout structure with +78% buyer delta dominance. Testing key ₹1,305 all-time high resistance with shrinking sell volume."
    },
    {
        "symbol": "RELIANCE",
        "name": "Reliance Industries Ltd",
        "sector": "Energy",
        "price_tier": "above500",
        "fno_lot_size": 250,
        "ltp": 1328.40,
        "change_pct": 0.55,
        "volume_surge": 0.49,
        "rsi": 62.5,
        "ema_status": "EMA 9 > 21 > 50 Bullish Alignment",
        "buyer_strength": 76,
        "pre_breakout_setup": "Multi-Week Range Squeeze",
        "pivot_resistance": 1340.00,
        "dist_to_pivot": "-0.8%",
        "recommended_call": "1340 CE @ ₹22.00",
        "option_lot_margin": "₹5,500",
        "signal": "STRONG BUY",
        "ai_confidence": 94,
        "possibility_score": 94,
        "news_catalyst": "Telecom ARPU tariff revision flow-through + retail margin expansion.",
        "gemini_thesis": "Multi-week accumulation coil resting at ₹1,328. Institutional limit bids absorbing offers; energy coiling for a push to ₹1,365."
    },
    {
        "symbol": "INFY",
        "name": "Infosys Ltd",
        "sector": "IT",
        "price_tier": "above500",
        "fno_lot_size": 400,
        "ltp": 1928.30,
        "change_pct": 0.70,
        "volume_surge": 0.50,
        "rsi": 62.0,
        "ema_status": "EMA 9 > 21 > 50 Bullish Alignment",
        "buyer_strength": 73,
        "pre_breakout_setup": "Cup & Handle Handle Coil",
        "pivot_resistance": 1945.00,
        "dist_to_pivot": "-0.8%",
        "recommended_call": "1940 CE @ ₹26.00",
        "option_lot_margin": "₹10,400",
        "signal": "STRONG BUY",
        "ai_confidence": 92,
        "possibility_score": 92,
        "news_catalyst": "Mega cloud deal renewal with European financial conglomerate.",
        "gemini_thesis": "Textbook Cup & Handle handle compression above ₹1,910 support. Delivery volume dry-up on pullbacks confirms accumulation."
    },
    {
        "symbol": "SUNPHARMA",
        "name": "Sun Pharmaceutical Industries",
        "sector": "Pharma",
        "price_tier": "above500",
        "fno_lot_size": 350,
        "ltp": 1845.00,
        "change_pct": 0.40,
        "volume_surge": 0.45,
        "rsi": 58.0,
        "ema_status": "EMA 9 > 21 Bullish",
        "buyer_strength": 67,
        "pre_breakout_setup": "High-Tight Flag Compression",
        "pivot_resistance": 1860.00,
        "dist_to_pivot": "-0.8%",
        "recommended_call": "1860 CE @ ₹24.50",
        "option_lot_margin": "₹8,575",
        "signal": "ACCUMULATE",
        "ai_confidence": 88,
        "possibility_score": 88,
        "news_catalyst": "USFDA approval for novel dermatological formulation with market exclusivity.",
        "gemini_thesis": "High-tight bull flag consolidation breaking out on hourly charts. Specialty pipeline growth supports breakout."
    },
    {
        "symbol": "TCS",
        "name": "Tata Consultancy Services Ltd",
        "sector": "IT",
        "price_tier": "above500",
        "fno_lot_size": 175,
        "ltp": 4215.50,
        "change_pct": 0.60,
        "volume_surge": 0.48,
        "rsi": 61.0,
        "ema_status": "EMA 9 > 21 Golden Crossover",
        "buyer_strength": 72,
        "pre_breakout_setup": "Ascending Triangle Near Highs",
        "pivot_resistance": 4240.00,
        "dist_to_pivot": "-0.5%",
        "recommended_call": "4250 CE @ ₹48.00",
        "option_lot_margin": "₹8,400",
        "signal": "PRE-BREAKOUT BUY",
        "ai_confidence": 91,
        "possibility_score": 91,
        "news_catalyst": "Large banking technology transformation contract win in North America.",
        "gemini_thesis": "Ascending triangle compression backed by foreign institutional buying and positive delta expansion across IT sector."
    },

    # ── Test Fixtures for Regulatory Exclusion Gating ─────────────────────────
    # 1. Banned F&O Stock (MWPL > 95% - Must be strictly avoided & excluded by screener)
    {
        "symbol": "HINDCOPPER",
        "name": "Hindustan Copper Ltd",
        "sector": "Metal",
        "price_tier": "under250",
        "fno_lot_size": 2650,
        "ltp": 242.10,
        "change_pct": 1.20,
        "volume_surge": 1.85,
        "rsi": 64.0,
        "ema_status": "EMA 9 > 21 Bullish",
        "buyer_strength": 68,
        "pre_breakout_setup": "Ascending Triangle",
        "pivot_resistance": 248.0,
        "dist_to_pivot": "-2.4%",
        "recommended_call": "245 CE @ ₹8.20",
        "option_lot_margin": "₹21,730",
        "signal": "PRE-BREAKOUT BUY",
        "ai_confidence": 88,
        "possibility_score": 88,
        "is_fo_ban": True,
        "mwpl_percent": 97.4,
        "listing_group": "EQ",
        "series": "EQ",
        "is_z_group": False,
        "news_catalyst": "Copper demand surge on global EV grid transition.",
        "gemini_thesis": "Copper spot rally driving speculative OI buildup."
    },
    # 2. Distressed Z-Group Stock (BSE Group Z / NSE Series BZ - Must be strictly avoided & excluded)
    {
        "symbol": "RCOM",
        "name": "Reliance Communications Ltd",
        "sector": "Infrastructure",
        "price_tier": "under250",
        "fno_lot_size": 0,
        "ltp": 1.85,
        "change_pct": -4.80,
        "volume_surge": 0.10,
        "rsi": 32.0,
        "ema_status": "Bearish Breakdown",
        "buyer_strength": 15,
        "pre_breakout_setup": "Distressed Bottom Coil",
        "pivot_resistance": 2.20,
        "dist_to_pivot": "-18.9%",
        "recommended_call": "None (No Derivatives)",
        "option_lot_margin": "N/A",
        "signal": "REJECTED - Z GROUP",
        "ai_confidence": 10,
        "possibility_score": 10,
        "is_fo_ban": False,
        "mwpl_percent": 0.0,
        "listing_group": "Z",
        "series": "BZ",
        "is_z_group": True,
        "news_catalyst": "Insolvency debt resolution hearings under NCLT.",
        "gemini_thesis": "Distressed penny stock in liquidation."
    }
]


@app.get("/api/screener/stocks")
async def get_screener_stocks(
    sector: Optional[str] = None,
    price_tier: Optional[str] = None,
    setup: Optional[str] = None,
    signal: Optional[str] = None,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    refresh: Optional[bool] = Query(False)
):
    """
    Returns list of screened Indian F&O equities identified for upward momentum.
    Uses the institutional ScreenerEngine for parallel technical, news, and option analysis.
    STRICT REGULATORY COMPLIANCE GATING:
    - Automatically avoids and filters out any security currently in the NSE F&O Ban Period (MWPL > 95%).
    - Automatically avoids and filters out any security belonging to BSE/NSE Z Group or BZ/BE/SZ/T2T series.
    """
    from trading_engine.screener import screener_engine
    scan_res = await screener_engine.run_market_scan(force=bool(refresh))
    all_stocks = scan_res.get("stocks", [])

    stocks = list(all_stocks)
    if sector and sector.lower() not in ("all", ""):
        sec_list = [sec.strip().lower() for sec in sector.split(",") if sec.strip()]
        stocks = [s for s in stocks if s.get("sector", "").lower() in sec_list]
    if price_tier and price_tier.lower() not in ("all", ""):
        stocks = [s for s in stocks if s.get("price_tier", "").lower() == price_tier.lower()]
    if min_price is not None:
        stocks = [s for s in stocks if float(s.get("ltp", 0)) >= min_price]
    if max_price is not None and max_price < 5000:
        stocks = [s for s in stocks if float(s.get("ltp", 0)) <= max_price]
    if setup and setup.lower() not in ("all", ""):
        s_lower = setup.lower()
        if s_lower == "squeeze":
            stocks = [s for s in stocks if "squeeze" in s.get("pre_breakout_setup", "").lower()]
        elif s_lower == "pivot":
            stocks = [s for s in stocks if abs(float(str(s.get("dist_to_pivot", "0")).replace("%", "").replace("+", ""))) <= 1.5]
        elif s_lower == "surge":
            stocks = [s for s in stocks if s.get("buyer_strength", 0) >= 72]
        elif s_lower == "strong":
            stocks = [s for s in stocks if s.get("possibility_score", 0) >= 90]
    if signal and signal.lower() not in ("all", ""):
        stocks = [s for s in stocks if s.get("signal", "").lower() == signal.lower()]

    budget_count = sum(1 for s in all_stocks if s.get("price_tier") == "under250" or float(s.get("ltp", 0)) < 250)
    squeeze_count = sum(1 for s in all_stocks if "squeeze" in s.get("pre_breakout_setup", "").lower())
    top_pick = all_stocks[0] if all_stocks else None

    return {
        "status": "ok",
        "timestamp": scan_res.get("timestamp", datetime.now().isoformat()),
        "total_scanned": scan_res.get("total_scanned", len(all_stocks)),
        "total_matched": len(stocks),
        "excluded_ban_count": scan_res.get("excluded_ban_count", 0),
        "excluded_z_group_count": scan_res.get("excluded_z_group_count", 0),
        "excluded_ban_symbols": scan_res.get("excluded_ban_symbols", []),
        "excluded_z_symbols": scan_res.get("excluded_z_symbols", []),
        "regulatory_status": scan_res.get("regulatory_status", {
            "fo_ban_filter_active": True,
            "z_group_filter_active": True,
            "excluded_ban_stocks": [],
            "excluded_z_stocks": []
        }),
        "budget_count": budget_count,
        "squeeze_count": squeeze_count,
        "top_pick": top_pick,
        "stocks": stocks
    }


@app.post("/api/screener/ai-analyze")
async def analyze_stock_with_gemini(payload: Dict[str, Any] = Body(default={})):
    """
    Performs institutional Gemini AI analysis on a screened stock to validate upward momentum.
    Uses real Gemini 3.8 Flash API when GEMINI_API_KEY is configured in KeyVault/environment,
    with institutional quantitative rule engine fallback.
    """
    from trading_engine.screener import screener_engine
    symbol = (payload.get("symbol") or "RELIANCE").upper().strip()
    return await screener_engine.analyze_stock_deep_dive(symbol)


@app.get("/api/screener/tracked")
async def get_tracked_recommendations():
    """
    Returns active tracked recommendations, immutable history performance ledger, and aggregate KPIs.
    """
    from trading_engine.screener.recommendations_store import recommendations_store
    return recommendations_store.get_all()


@app.post("/api/screener/track")
async def track_stock_recommendation(payload: Dict[str, Any] = Body(default={})):
    """
    Locks and registers a new active recommendation from screened stock data.
    """
    from trading_engine.screener.recommendations_store import recommendations_store
    from trading_engine.screener import screener_engine
    
    stock = payload.get("stock")
    symbol = payload.get("symbol")
    custom_horizon = int(payload.get("custom_horizon_days", 5))

    if not stock and symbol:
        scan_res = screener_engine.get_latest_results()
        for s in scan_res.get("stocks", []):
            if s.get("symbol") == symbol.upper():
                stock = s
                break

    if not stock:
        raise HTTPException(status_code=400, detail="Stock metadata or valid symbol is required to track.")

    rec = recommendations_store.track_recommendation(stock, custom_horizon_days=custom_horizon)
    return {"status": "ok", "recommendation": rec}


@app.post("/api/screener/evaluate")
async def evaluate_tracked_recommendations():
    """
    Evaluates all active recommendations against current market prices and timeline.
    """
    from trading_engine.screener.recommendations_store import recommendations_store
    res = recommendations_store.evaluate_all()
    return {"status": "ok", "data": res}


@app.post("/api/screener/reanalyze")
async def reanalyze_tracked_recommendation(payload: Dict[str, Any] = Body(default={})):
    """
    Runs AI and order flow re-analysis for an active recommendation to flag anomalies and harvest fresh news.
    """
    from trading_engine.screener.recommendations_store import recommendations_store
    rec_id = payload.get("rec_id")
    if not rec_id:
        raise HTTPException(status_code=400, detail="rec_id is required.")
    rec = recommendations_store.reanalyze_recommendation(rec_id)
    return {"status": "ok", "recommendation": rec}


@app.post("/api/screener/close")
async def close_tracked_recommendation(payload: Dict[str, Any] = Body(default={})):
    """
    Manually closes an active recommendation and moves it to the history performance ledger.
    """
    from trading_engine.screener.recommendations_store import recommendations_store
    rec_id = payload.get("rec_id")
    reason = payload.get("reason", "MANUAL_EXIT")
    exit_stock = payload.get("exit_stock")
    exit_opt = payload.get("exit_option")

    if not rec_id:
        raise HTTPException(status_code=400, detail="rec_id is required.")

    rec = recommendations_store.close_recommendation(
        rec_id=rec_id,
        reason=reason,
        exit_stock=exit_stock,
        exit_option=exit_opt
    )
    return {"status": "ok", "recommendation": rec}


@app.post("/api/screener/untrack")
async def untrack_tracked_recommendation(payload: Dict[str, Any] = Body(default={})):
    """
    Untracks an active recommendation without recording it to closed history.
    """
    from trading_engine.screener.recommendations_store import recommendations_store
    symbol_or_id = payload.get("symbol") or payload.get("rec_id")
    if not symbol_or_id:
        raise HTTPException(status_code=400, detail="symbol or rec_id is required.")
    ok = recommendations_store.untrack_recommendation(symbol_or_id)
    return {"status": "ok", "untracked": ok}


@app.post("/api/screener/refresh-symbol")
async def refresh_screener_symbol(payload: Dict[str, Any] = Body(default={})):
    """
    Refreshes the live spot quote and recommended option strike/premium for a single stock or index.
    """
    sym = payload.get("symbol")
    if not sym:
        raise HTTPException(status_code=400, detail="symbol is required.")
    from trading_engine.screener import screener_engine
    from trading_engine.screener.recommendations_store import recommendations_store

    updated = await screener_engine.refresh_single_symbol(sym)
    if not updated:
        raise HTTPException(status_code=404, detail=f"Could not refresh symbol {sym}")

    active_rec = None
    try:
        recommendations_store.evaluate_all({sym: updated["ltp"]})
        all_recs = recommendations_store.get_all()
        for r in all_recs.get("active", []):
            if r.get("symbol") == sym:
                active_rec = r
                break
    except Exception:
        pass

    return {
        "status": "ok",
        "symbol": sym,
        "stock": updated,
        "updated_stock": updated,
        "active_rec": active_rec,
        "active_recommendation": active_rec
    }


async def run_screener_scheduler():
    """
    Background scheduler for autonomous pre-market stock screening:
    - Triggers initial scan on boot if not already present.
    - Every 60 seconds, checks if current IST time matches the configured auto_scan_time (08:45 AM).
    - If 08:45 AM IST on weekday, executes an autonomous market scan and caches results.
    """
    from trading_engine.screener import screener_engine
    await asyncio.sleep(5)  # Wait for boot completion
    try:
        if not screener_engine.get_latest_results().get("stocks"):
            logger.info("ScreenerScheduler: Bootstrapping initial pre-breakout stock scan...")
            await screener_engine.run_market_scan(force=False)
    except Exception as e:
        logger.warning(f"ScreenerScheduler initial scan error: {e}")

    last_triggered_date = None
    while True:
        try:
            await asyncio.sleep(60)
            cfg = app_config_manager.get_config().screener
            if not cfg.auto_scan_enabled:
                continue

            from datetime import timezone, timedelta
            ist_now = datetime.now(timezone(timedelta(hours=5, minutes=30)))
            today_str = ist_now.strftime("%Y-%m-%d")

            # Weekdays only (0=Mon, 4=Fri)
            if ist_now.weekday() > 4:
                continue

            target_time = (cfg.auto_scan_time or "08:45").strip()
            cur_time_str = ist_now.strftime("%H:%M")

            if cur_time_str == target_time and last_triggered_date != today_str:
                logger.info(f"ScreenerScheduler: Triggering autonomous pre-market scan at {cur_time_str} IST...")
                await screener_engine.run_market_scan(force=True)
                last_triggered_date = today_str
                logger.info("ScreenerScheduler: Autonomous 08:45 AM pre-market scan completed successfully.")
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.warning(f"ScreenerScheduler loop error: {e}")



# ── Screener Configuration & KeyVault Endpoints ───────────────────────────────

@app.get("/api/screener/config")
async def get_screener_config():
    """
    Returns active screener configuration parameters and KeyVault status of Gemini API key.
    Raw API keys are NEVER returned to prevent leakage.
    """
    from dataclasses import asdict
    from trading_engine.core.keyvault import get_gemini_credentials
    cfg = app_config_manager.get_config().screener
    gemini_vault = get_gemini_credentials()
    return {
        "status": "ok",
        "screener": asdict(cfg),
        "gemini_vault": gemini_vault
    }


@app.post("/api/screener/config")
async def update_screener_config(payload: Dict[str, Any] = Body(...)):
    """
    Updates screener configuration and saves Gemini API Key securely to KeyVault.
    Zero-leakage: raw API key is stored in encrypted KeyVault, never in flat JSON.
    """
    from dataclasses import asdict
    from trading_engine.core.keyvault import set_gemini_api_key, get_gemini_credentials

    # 1. Update Gemini API Key in KeyVault if passed (and not placeholder)
    if "gemini_api_key" in payload:
        raw_key = str(payload.get("gemini_api_key") or "").strip()
        if raw_key and "..." not in raw_key:
            set_gemini_api_key(raw_key)
        elif raw_key == "":
            set_gemini_api_key("")

    # 2. Extract screener parameters
    scr_data = payload.get("screener", payload)
    # Strip sensitive key from json persistence
    scr_clean = {k: v for k, v in scr_data.items() if k != "gemini_api_key"}

    app_config_manager.update({"screener": scr_clean})
    active_cfg = app_config_manager.get_config().screener

    return {
        "status": "ok",
        "message": "Screener configuration & KeyVault updated successfully",
        "screener": asdict(active_cfg),
        "gemini_vault": get_gemini_credentials()
    }


@app.post("/api/screener/test-gemini")
async def test_gemini_connection(payload: Dict[str, Any] = Body(default={})):
    """
    Tests live connectivity and quota with Google Gemini API using KeyVault credentials.
    Returns latency and active model verification.
    """
    import time
    from trading_engine.core.keyvault import get_secret
    from trading_engine.core.credentials import SecretKey

    # Check key from payload first (if testing unsaved key in UI), else KeyVault
    test_key = (payload.get("gemini_api_key") or "").strip()
    if not test_key or "..." in test_key:
        test_key = get_secret(SecretKey.GEMINI_API_KEY) or get_secret("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")

    if not test_key:
        return JSONResponse(
            status_code=400,
            content={"status": "error", "message": "Gemini API Key is not configured in KeyVault."}
        )

    model = payload.get("model") or app_config_manager.get_config().screener.gemini_model or "gemini-3.8-flash"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={test_key}"

    start_t = time.perf_counter()
    try:
        import httpx
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(
                url,
                json={
                    "contents": [{"parts": [{"text": "Ping test. Respond with only: OK"}]}],
                    "generationConfig": {"temperature": 0.0, "maxOutputTokens": 10}
                }
            )
            elapsed = time.perf_counter() - start_t
            if resp.status_code == 200:
                return {
                    "status": "ok",
                    "message": f"Successfully connected to Gemini API ({model})",
                    "latency_ms": int(round(elapsed * 1000)),
                    "model": model
                }
            else:
                err_text = resp.text
                try:
                    err_json = resp.json()
                    err_text = err_json.get("error", {}).get("message", resp.text)
                except Exception:
                    pass
                return JSONResponse(
                    status_code=400,
                    content={"status": "error", "message": f"Gemini API returned error: {err_text}"}
                )
    except Exception as e:
        return JSONResponse(
            status_code=500,
            content={"status": "error", "message": f"Connection to Gemini API failed: {str(e)}"}
        )


@app.post("/api/screener/config/reset")
async def reset_screener_config():
    """Resets screener configuration to recommended defaults."""
    from dataclasses import asdict
    from trading_engine.core.keyvault import get_gemini_credentials
    from trading_engine.core.app_config import ScreenerConfig
    app_config_manager.update({"screener": asdict(ScreenerConfig())})
    return {
        "status": "ok",
        "message": "Screener configuration reset to defaults",
        "screener": asdict(app_config_manager.get_config().screener),
        "gemini_vault": get_gemini_credentials()
    }



# ── Live Trading Autonomous Endpoints ─────────────────────────────────────

@app.get("/api/live/state")
async def get_live_trading_state():
    """Returns current active live trade, summary, arming status, and subtabs."""
    return live_trade_daemon.get_state()


@app.post("/api/live/reset-pause")
async def reset_live_pause(payload: Dict[str, Any] = Body(default={})):
    """Resets the dynamic cooling pause and consecutive loss streak."""
    segment = payload.get("segment", "all")
    res = live_trade_daemon.reset_pause(segment=segment)
    try:
        await broadcast_live_full_state()
    except Exception:
        pass
    return {"status": "success", "result": res, "state": live_trade_daemon.get_state()}


@app.post("/api/live/toggle")
async def toggle_live_trading_armed(payload: Dict[str, Any] = Body(default={})):
    """Toggles or sets the master live trading safety arming switch."""
    if "armed" in payload:
        armed = live_trade_daemon.set_armed(bool(payload["armed"]))
    else:
        armed = live_trade_daemon.toggle_armed()
    try:
        await broadcast_live_full_state()
    except Exception:
        pass
    return {
        "status": "ok",
        "is_armed": armed,
        "message": "Live Trading is ARMED (Active)" if armed else "Live Trading is DISARMED (Standby)",
        "state": live_trade_daemon.get_state()
    }


@app.post("/api/live/segment-mode")
async def set_live_segment_mode(payload: Dict[str, Any] = Body(default={})):
    """Sets the 3-mode toggle ('Disabled', 'Manual', 'Automatic') for a specific segment."""
    segment = payload.get("segment", "index")
    mode = payload.get("mode", "Disabled")
    try:
        res = live_trade_daemon.set_segment_mode(segment=segment, mode=mode)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        await broadcast_live_full_state()
    except Exception:
        pass
    return {"status": "ok", "result": res, "state": live_trade_daemon.get_state()}


@app.post("/api/live/enter-recommendation")
async def enter_live_recommendation(payload: Dict[str, Any] = Body(default={})):
    """Executes a trade entry for an AI recommendation when confirmed by user in Manual Mode."""
    segment = payload.get("segment", "index")
    try:
        trade_obj = live_trade_daemon.enter_recommendation(segment=segment)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        await broadcast_live_full_state()
    except Exception:
        pass
    return {"status": "ok", "trade": trade_obj, "state": live_trade_daemon.get_state()}


@app.post("/api/live/dismiss-recommendation")
async def dismiss_live_recommendation(payload: Dict[str, Any] = Body(default={})):
    """Dismisses an active AI recommendation."""
    segment = payload.get("segment", "index")
    res = live_trade_daemon.dismiss_recommendation(segment=segment)
    try:
        await broadcast_live_full_state()
    except Exception:
        pass
    return {"status": "ok", "result": res, "state": live_trade_daemon.get_state()}


@app.get("/api/live/recommendations")
async def get_live_recommendations():
    """Returns all current AI recommendations across Index, MCX, and Gold."""
    return {
        "status": "ok",
        "recommendations": live_trade_daemon.recommendations,
        "active_recommendation": live_trade_daemon.get_active_recommendation()
    }


@app.get("/api/audit/evaluations")
async def get_audit_evaluations(symbol: Optional[str] = None, limit: int = 50):
    """Returns recent persistent trade evaluation audit logs and checklist snapshots."""
    try:
        from trading_engine.quant_core.audit_logger import get_recent_audit_evaluations
        evaluations = get_recent_audit_evaluations(symbol=symbol, limit=limit)
        return {
            "status": "ok",
            "symbol": symbol,
            "count": len(evaluations),
            "evaluations": evaluations
        }
    except Exception as e:
        logger.error(f"Error reading audit evaluations: {e}")
        return {"status": "error", "message": str(e), "evaluations": []}


@app.post("/api/live/exit")
async def exit_live_trading_active_trade(payload: Dict[str, Any] = Body(default={})):
    """1-click Market Exit for the active live trade."""
    trade_id = payload.get("trade_id")
    res = live_trade_daemon.force_exit_active_trade(trade_id=trade_id)
    try:
        await broadcast_live_full_state()
    except Exception:
        pass
    return res


@app.post("/api/live/modify-target")
@app.post("/api/live/modify")
async def modify_live_trading_target(payload: Dict[str, Any] = Body(default={})):
    """Modifies Target and/or Stop Loss for the active live position."""
    trade_id = payload.get("trade_id")
    target = payload.get("target") or payload.get("new_target")
    sl = payload.get("sl") or payload.get("new_sl")
    entry_price = payload.get("entry_price") or payload.get("new_entry_price") or payload.get("entry_rate")
    res = live_trade_daemon.modify_active_trade(trade_id=trade_id, new_target=target, new_sl=sl, new_entry_price=entry_price)
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("message", "Modification failed."))
    try:
        await broadcast_live_full_state()
    except Exception:
        pass
    return res


@app.post("/api/live/reset")
async def reset_live_trading_account(payload: Dict[str, Any] = Body(default={})):
    """Resets live account balance to initial capital and clears logs with segregated 3-segment funds."""
    eq_cap = float(payload.get("equity_capital", payload.get("stock_capital", payload.get("capital", 20000.0))))
    comm_cap = float(payload.get("commodity_capital", payload.get("crude_capital", 50000.0)))
    gold_cap = float(payload.get("gold_capital", 50000.0))
    live_trade_daemon.reset_state(equity_capital=eq_cap, commodity_capital=comm_cap, gold_capital=gold_cap)
    try:
        await broadcast_live_full_state()
    except Exception:
        pass
    return live_trade_daemon.get_state()


@app.post("/api/live/sync")
async def sync_live_trading_broker():
    """Forces direct synchronization with ICICI Direct Breeze API in background thread."""
    try:
        sync_res = await asyncio.to_thread(live_trade_daemon.sync_broker_data, force=True)
    except Exception as e:
        logger.error(f"Error during async broker sync: {e}")
        sync_res = {"status": "error", "message": str(e)}
    try:
        await broadcast_live_full_state()
    except Exception:
        pass
    return {
        "status": "ok",
        "sync_result": sync_res,
        "state": live_trade_daemon.get_state()
    }


@app.post("/api/live/record-trade")
async def record_live_broker_trade(payload: Dict[str, Any] = Body(...)):
    """
    Records or reconciles a manual trade placed directly in ICICI Direct (Web/App)
    so it immediately updates live trade details, stats, capital, and PnL.
    """
    res = live_trade_daemon.record_manual_trade(payload)
    try:
        await broadcast_live_full_state()
    except Exception:
        pass
    return {
        "status": res.get("status", "ok"),
        "result": res,
        "state": live_trade_daemon.get_state()
    }


@app.post("/api/live/trade/edit")
async def edit_live_closed_trade(payload: Dict[str, Any] = Body(default={})):
    """Edits a closed live trade (entry/exit time, prices, charges, reason)."""
    trade_id = payload.get("trade_id") or payload.get("id")
    res = live_trade_daemon.edit_closed_trade(trade_id=trade_id, updates=payload)
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("message", "Edit failed."))
    try:
        await broadcast_live_full_state()
    except Exception:
        pass
    return res


@app.delete("/api/live/trade/{trade_id}")
async def delete_live_broker_trade(trade_id: str):
    """Deletes an erroneously recorded trade from live trade history."""
    res = live_trade_daemon.delete_trade(trade_id)
    try:
        await broadcast_live_full_state()
    except Exception:
        pass
    return {
        "status": res.get("status", "ok"),
        "result": res,
        "state": live_trade_daemon.get_state()
    }


@app.post("/api/live/trade/edit")
async def edit_live_closed_trade(payload: Dict[str, Any] = Body(default={})):
    """Edits a closed live trade (entry/exit time, prices, charges, reason)."""
    trade_id = payload.get("trade_id") or payload.get("id")
    res = live_trade_daemon.edit_closed_trade(trade_id=trade_id, updates=payload)
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("message", "Edit failed."))
    try:
        await broadcast_live_full_state()
    except Exception:
        pass
    return res


_live_websockets: List[WebSocket] = []

def register_live_client(ws: WebSocket):
    if ws not in _live_websockets:
        _live_websockets.append(ws)

def unregister_live_client(ws: WebSocket):
    if ws in _live_websockets:
        try:
            _live_websockets.remove(ws)
        except ValueError:
            pass

async def _broadcast_live_tick(packet: Dict[str, Any]):
    if not _live_websockets:
        return
    dead = []
    for ws in list(_live_websockets):
        try:
            await asyncio.wait_for(ws.send_json(packet), timeout=0.15)
        except Exception:
            dead.append(ws)
    for ws in dead:
        unregister_live_client(ws)

async def broadcast_live_full_state():
    """Broadcasts full live trading state packet to all connected /ws/live clients."""
    if not _live_websockets:
        return
    packet = {
        "type": "LIVE_FULL_STATE",
        "state": live_trade_daemon.get_state(),
        "timestamp": datetime.now().isoformat()
    }
    dead = []
    for ws in list(_live_websockets):
        try:
            await asyncio.wait_for(ws.send_json(packet), timeout=0.25)
        except Exception:
            dead.append(ws)
    for ws in dead:
        unregister_live_client(ws)

@app.websocket("/ws/live")
async def live_websocket_endpoint(ws: WebSocket):
    token = ws.cookies.get("quant_session") or ws.query_params.get("token")
    if not validate_session(token):
        await ws.close(code=4401, reason="2FA Required")
        return
    await ws.accept()
    register_live_client(ws)
    try:
        init_state = live_trade_daemon.get_state()
        await ws.send_json({"type": "LIVE_INIT", "state": init_state})
        while True:
            msg = await ws.receive_text()
            data = json.loads(msg)
            if data.get("type") == "PING":
                await ws.send_json({"type": "PONG"})
    except WebSocketDisconnect:
        unregister_live_client(ws)
    except Exception:
        unregister_live_client(ws)
    except WebSocketDisconnect:
        unregister_paper_client(ws)
    except Exception:
        unregister_paper_client(ws)



# ── Simulation Replay Endpoints ──────────────────────────────────────────────

AVAILABLE_SIM_DATES = [
    "2026-10-13", "2026-10-12", "2026-10-09", "2026-10-08", "2026-10-07", "2026-10-06", "2026-10-05",
    "2026-10-01", "2026-09-30", "2026-09-29", "2026-09-28", "2026-09-25"
]

def load_sim_candles_from_db(sim_date: str) -> pd.DataFrame:
    """Indexed fast query for 1-minute candles on a given date (runs in ~0.3s)."""
    start_ts = f"{sim_date} 00:00:00+05:30"
    end_ts = f"{sim_date} 23:59:59+05:30"
    for s in ['NIFTY-I', 'NIFTY', 'NIFTY 50']:
        q = text("""
            SELECT timestamp, open, high, low, close, volume 
            FROM minute_candles 
            WHERE symbol = :sym 
              AND timestamp >= :start_ts 
              AND timestamp <= :end_ts
            ORDER BY timestamp ASC
        """)
        with state.db_engine.connect() as conn:
            df = pd.read_sql(q, conn, params={"sym": s, "start_ts": start_ts, "end_ts": end_ts})
        if not df.empty:
            df["timestamp"] = pd.to_datetime(df["timestamp"]).dt.tz_convert("Asia/Kolkata")
            return df

    # Fallback to tick_data
    try:
        is_pg = getattr(state.db_engine.dialect, "name", "") == "postgresql"
        with state.db_engine.connect() as conn:
            if is_pg:
                q_t = text("""
                    SELECT 
                        date_trunc('minute', timestamp) AS timestamp,
                        (array_agg(price ORDER BY timestamp ASC))[1] AS open,
                        MAX(price) AS high,
                        MIN(price) AS low,
                        (array_agg(price ORDER BY timestamp DESC))[1] AS close,
                        CASE WHEN MAX(volume) > MIN(volume) THEN MAX(volume) - MIN(volume) ELSE COUNT(*) END AS volume
                    FROM tick_data
                    WHERE symbol IN ('NIFTY', 'NIFTY 50', 'NIFTY-I')
                      AND timestamp >= :start_ts
                      AND timestamp <= :end_ts
                      AND (timestamp AT TIME ZONE 'Asia/Kolkata')::time >= '09:15:00'
                      AND (timestamp AT TIME ZONE 'Asia/Kolkata')::time <= '15:30:00'
                    GROUP BY date_trunc('minute', timestamp)
                    ORDER BY timestamp ASC
                """)
                df = pd.read_sql(q_t, conn, params={"start_ts": start_ts, "end_ts": end_ts})
            else:
                q_t = text("""
                    SELECT timestamp, price, volume
                    FROM tick_data
                    WHERE symbol IN ('NIFTY', 'NIFTY 50', 'NIFTY-I')
                      AND timestamp >= :start_ts
                      AND timestamp <= :end_ts
                    ORDER BY timestamp ASC
                """)
                raw_df = pd.read_sql(q_t, conn, params={"start_ts": start_ts, "end_ts": end_ts})
                if not raw_df.empty:
                    raw_df["ts_dt"] = pd.to_datetime(raw_df["timestamp"])
                    res = raw_df.set_index("ts_dt").resample("1min").agg({
                        "price": ["first", "max", "min", "last"],
                        "volume": lambda x: int(x.max() - x.min()) if (len(x) > 0 and x.max() > x.min()) else len(x)
                    }).dropna()
                    res.columns = ["open", "high", "low", "close", "volume"]
                    res["timestamp"] = res.index
                    df = res.reset_index(drop=True)[["timestamp", "open", "high", "low", "close", "volume"]]
                else:
                    df = pd.DataFrame()

            if not df.empty:
                df["timestamp"] = pd.to_datetime(df["timestamp"]).dt.tz_convert("Asia/Kolkata")
                return df
    except Exception as e:
        print(f"Error loading sim candles from tick_data: {e}", flush=True)

    return pd.DataFrame()


_cached_sim_dates: List[str] = []
_last_dates_fetch_ts: float = 0.0

@app.get("/api/simulation/dates")
async def get_simulation_dates():
    """Returns available trading dates dynamically from DB with fallback, capped at 30 to prevent UI hangs."""
    global _cached_sim_dates, _last_dates_fetch_ts
    now = time.time()

    try:
        from zoneinfo import ZoneInfo
        tz_kolkata = ZoneInfo("Asia/Kolkata")
    except Exception:
        from datetime import timezone, timedelta
        tz_kolkata = timezone(timedelta(hours=5, minutes=30))
    from trading_engine.core.trading_calendar import is_trading_day as _cal_is_trading_day
    now_ist = datetime.now(tz_kolkata)
    today_str = now_ist.strftime("%Y-%m-%d")
    is_weekday = _cal_is_trading_day(now_ist.date())

    # Cache for 600 seconds so rapid UI renders never block or hang the DB
    if _cached_sim_dates and (now - _last_dates_fetch_ts < 600):
        dates_copy = list(_cached_sim_dates)
        if is_weekday and today_str not in dates_copy:
            dates_copy.insert(0, today_str)
        return {"dates": dates_copy[:30], "today": today_str}

    try:
        is_pg = getattr(state.db_engine.dialect, "name", "") == "postgresql"
        if is_pg:
            q = text("""
                SELECT DISTINCT (timestamp AT TIME ZONE 'Asia/Kolkata')::date AS trade_date
                FROM minute_candles
                WHERE symbol IN ('NIFTY-I', 'NIFTY', 'NIFTY 50')
                  AND timestamp >= NOW() - INTERVAL '45 days'
                ORDER BY trade_date DESC
                LIMIT 30
            """)
        else:
            q = text("""
                SELECT DISTINCT date(timestamp) AS trade_date
                FROM minute_candles
                ORDER BY trade_date DESC
                LIMIT 30
            """)
        def _fetch_dates_sync():
            with state.db_engine.connect() as conn:
                return conn.execute(q).fetchall()
        rows = await asyncio.to_thread(_fetch_dates_sync)
        dates = [str(r[0]) for r in rows if r[0]]
        if is_weekday and today_str not in dates:
            dates.insert(0, today_str)

        if dates:
            _cached_sim_dates = dates[:30]
            _last_dates_fetch_ts = now
            return {"dates": _cached_sim_dates, "today": today_str}
    except Exception as e:
        print(f"Error fetching sim dates from DB: {e}", flush=True)

    fallback = list(AVAILABLE_SIM_DATES)
    if is_weekday and today_str not in fallback:
        fallback.insert(0, today_str)
    return {"dates": fallback[:30], "today": today_str}


@app.get("/api/tunnel")
async def get_tunnel_status():
    """Returns active Cloudflare tunnel URL and Telegram notification status."""
    state_file = STATIC_DIR.parent / "tunnel_state.json"
    if state_file.exists():
        try:
            with open(state_file, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {"status": "inactive", "url": None}


@app.post("/api/simulation/start")
async def start_simulation(payload: Dict[str, Any] = Body(...)):
    """Starts historical session replay at user-defined speed with auto-execution."""
    raw_date = payload.get("date")
    if isinstance(raw_date, str) and len(raw_date.strip()) == 10:
        sim_date = raw_date.strip()
    else:
        sim_date = "2026-10-09"

    try:
        speed = int(payload.get("speed", 10))
    except (ValueError, TypeError):
        speed = 10

    if state.simulation_task and not state.simulation_task.done():
        state.simulation_active = False
        state.simulation_task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(state.simulation_task), timeout=0.2)
        except Exception:
            pass

    state.simulation_run_id += 1
    current_run_id = state.simulation_run_id
    state.mode = "simulation"
    state.simulation_date = sim_date
    state.simulation_speed = max(1, min(100, speed))
    state.simulation_active = True
    state.simulation_paused = False
    state.simulation_candles = []
    state.simulation_markers = []

    # Reset Paper Portfolio & Strategy Detector for fresh session replay
    state.paper_adapter = PaperAdapter(state.cfg)
    state.strategy_detector.reset_session()

    # Load session data asynchronously in thread pool to prevent blocking asyncio loop
    df = await asyncio.to_thread(load_sim_candles_from_db, sim_date)
    records = df.to_dict(orient="records") if not df.empty else []

    total_bars = len(records)
    state.simulation_progress = {
        "current_bar": 0,
        "total_bars": total_bars,
        "current_time": "09:15 IST",
        "active": True,
        "paused": False,
        "speed": state.simulation_speed,
        "date": sim_date
    }

    # Pre-populate opening 15 bars so chart can render instantly
    initial_candles = []
    init_count = min(15, total_bars)
    for i in range(init_count):
        r = records[i]
        ts = r["timestamp"]
        c_bar = {
            "time": int(ts.timestamp()),
            "timestamp": int(ts.timestamp()),
            "time_str": ts.strftime("%Y-%m-%d %H:%M"),
            "open": round(float(r["open"]), 2),
            "high": round(float(r["high"]), 2),
            "low": round(float(r["low"]), 2),
            "close": round(float(r["close"]), 2),
            "volume": int(r["volume"])
        }
        initial_candles.append(c_bar)
    state.simulation_candles = initial_candles.copy()

    # Launch background async replay loop with loaded records
    state.simulation_task = asyncio.create_task(run_simulation_replay_loop(records, sim_date, state.simulation_speed, current_run_id))
    return {
        "status": "started", 
        "date": sim_date, 
        "speed": state.simulation_speed,
        "total_bars": total_bars,
        "initial_candles": initial_candles
    }


@app.post("/api/simulation/pause")
async def pause_simulation():
    """Toggles pause/resume state of the running simulation."""
    if not state.simulation_active:
        raise HTTPException(status_code=400, detail="No active simulation running.")
    state.simulation_paused = not state.simulation_paused
    state.simulation_progress["paused"] = state.simulation_paused
    await broadcast_state()
    return {"status": "success", "paused": state.simulation_paused}


@app.post("/api/simulation/stop")
async def stop_simulation():
    """Stops the active simulation and restores predictor mode."""
    state.simulation_active = False
    state.simulation_paused = False
    if state.simulation_task and not state.simulation_task.done():
        state.simulation_task.cancel()
    state.simulation_progress["active"] = False
    state.mode = "predictor"
    await broadcast_state()
    return {"status": "stopped"}


# ── Asynchronous Simulation Replay Loop ──────────────────────────────────────

async def run_simulation_replay_loop(records: List[Dict[str, Any]], sim_date: str, speed: int, run_id: int):
    """Replays historical 1-minute market data bar-by-bar at defined speed."""
    print(f"Simulation Replay [Run #{run_id}]: Initializing replay for {sim_date} ({len(records)} bars) at {speed}x speed...", flush=True)
    state.simulation_progress["active"] = True
    state.simulation_progress["paused"] = False

    if not records:
        print(f"Simulation Replay: No data records for {sim_date}", flush=True)
        if state.simulation_run_id == run_id:
            state.simulation_active = False
            state.simulation_progress["active"] = False
        return

    try:
        # Dynamic delay per candle based on user-defined speed:
        # 1x -> 1.0s | 5x -> 0.35s | 10x -> 0.18s | 25x -> 0.08s | 50x -> 0.04s | 100x -> 0.02s
        speed_delays = {1: 1.0, 5: 0.35, 10: 0.18, 25: 0.08, 50: 0.04, 100: 0.02}
        nominal_delay = speed_delays.get(speed, max(0.02, 1.8 / max(1, speed)))
        history_buffer = []

        for i, bar in enumerate(records):
            while state.simulation_paused and state.simulation_active and state.simulation_run_id == run_id:
                await asyncio.sleep(0.3)

            if not state.simulation_active or state.simulation_run_id != run_id:
                break

            # Faster playback for opening 15 bars so chart initializes instantly
            bar_delay = 0.015 if i < 15 else nominal_delay

            ts = bar["timestamp"]
            c = float(bar["close"])
            h = float(bar["high"])
            l = float(bar["low"])
            o = float(bar["open"])
            vol = int(bar["volume"])

            state.current_spot = c
            state.simulation_progress["current_bar"] = i + 1
            state.simulation_progress["current_time"] = ts.strftime("%H:%M IST")

            # Rolling ATR & RSI
            history_buffer.append(bar)
            if len(history_buffer) > 200:
                history_buffer.pop(0)

            h_df = pd.DataFrame(history_buffer)
            tr = pd.concat([h_df["high"] - h_df["low"], (h_df["high"] - h_df["close"].shift(1)).abs(), (h_df["low"] - h_df["close"].shift(1)).abs()], axis=1).max(axis=1)
            atr_val = float(tr.rolling(14).mean().iloc[-1]) if len(h_df) >= 14 else 22.0

            delta = h_df["close"].diff()
            gain = delta.clip(lower=0).rolling(14).mean()
            loss = (-delta.clip(upper=0)).rolling(14).mean()
            rsi_val = float((100 - (100 / (1 + (gain / (loss + 1e-9))))).iloc[-1]) if len(h_df) >= 14 else 50.0

            state.current_atr = atr_val
            state.current_rsi = rsi_val

            candle_entry = {
                "time": int(ts.timestamp()),
                "timestamp": int(ts.timestamp()),
                "time_str": ts.strftime("%Y-%m-%d %H:%M"),
                "open": round(o, 2),
                "high": round(h, 2),
                "low": round(l, 2),
                "close": round(c, 2),
                "volume": vol
            }
            if i >= len(state.simulation_candles):
                state.simulation_candles.append(candle_entry)

            # ── 1. Check Active Paper Position Exit (Target / SL) ───────────
            exit_marker = None
            if state.paper_adapter.active_position:
                pos = state.paper_adapter.active_position
                if pos["side"] == "CE":
                    if h >= pos["target_price"] and l > pos["current_sl"]:
                        rec = state.paper_adapter.close_position("TARGET_HIT", pos["target_price"], ts)
                        exit_marker = {
                            "time": int(ts.timestamp()),
                            "position": "aboveBar",
                            "color": "#00d2ff",
                            "shape": "flag",
                            "text": f"★ TGT +{pos['target_price'] - pos['entry_price']:.1f}",
                            "type": "EXIT_TARGET"
                        }
                    elif l <= pos["current_sl"]:
                        rec = state.paper_adapter.close_position("STOP_LOSS", pos["current_sl"], ts)
                        exit_marker = {
                            "time": int(ts.timestamp()),
                            "position": "belowBar",
                            "color": "#ff3860",
                            "shape": "flag",
                            "text": f"✖ SL -{pos['entry_price'] - pos['current_sl']:.1f}",
                            "type": "EXIT_SL"
                        }
                else: # PE
                    if l <= pos["target_price"] and h < pos["current_sl"]:
                        rec = state.paper_adapter.close_position("TARGET_HIT", pos["target_price"], ts)
                        exit_marker = {
                            "time": int(ts.timestamp()),
                            "position": "belowBar",
                            "color": "#00d2ff",
                            "shape": "flag",
                            "text": f"★ TGT +{pos['entry_price'] - pos['target_price']:.1f}",
                            "type": "EXIT_TARGET"
                        }
                    elif h >= pos["current_sl"]:
                        rec = state.paper_adapter.close_position("STOP_LOSS", pos["current_sl"], ts)
                        exit_marker = {
                            "time": int(ts.timestamp()),
                            "position": "aboveBar",
                            "color": "#ff3860",
                            "shape": "flag",
                            "text": f"✖ SL -{pos['current_sl'] - pos['entry_price']:.1f}",
                            "type": "EXIT_SL"
                        }

                if exit_marker:
                    state.simulation_markers.append(exit_marker)

            # ── 2. AI Predictor Evaluation & Automatic Order Placement ───────
            entry_marker = None
            t_time = ts.time()
            # Alpha Window: 10:05 to 13:30 IST
            if (dtime(10, 5) <= t_time <= dtime(13, 30)):
                ret5 = float((c - h_df["close"].iloc[-5]) / h_df["close"].iloc[-5]) if len(h_df) >= 5 else 0.0
                atm_strike = int(round(c / 50.0) * 50)

                if rsi_val > 54.0 and ret5 > 0.0004:
                    update_dynamic_prediction(c, atr_val, rsi_val)
                    if state.paper_adapter.active_position is None:
                        pos = state.paper_adapter.open_position("NIFTY 50", "CE", c, atr_val, ts)
                        if pos:
                            entry_marker = {
                                "time": int(ts.timestamp()),
                                "position": "belowBar",
                                "color": "#00f2a9",
                                "shape": "arrowUp",
                                "text": f"▲ BUY CE @ {c:.0f}",
                                "type": "ENTRY_CE"
                            }
                            state.simulation_markers.append(entry_marker)

                elif rsi_val < 46.0 and ret5 < -0.0004:
                    update_dynamic_prediction(c, atr_val, rsi_val)
                    if state.paper_adapter.active_position is None:
                        pos = state.paper_adapter.open_position("NIFTY 50", "PE", c, atr_val, ts)
                        if pos:
                            entry_marker = {
                                "time": int(ts.timestamp()),
                                "position": "aboveBar",
                                "color": "#ff3860",
                                "shape": "arrowDown",
                                "text": f"▼ BUY PE @ {c:.0f}",
                                "type": "ENTRY_PE"
                            }
                            state.simulation_markers.append(entry_marker)
                else:
                    update_dynamic_prediction(c, atr_val, rsi_val)
            else:
                update_dynamic_prediction(c, atr_val, rsi_val)

            # ── 3. Modular Strategy Detection Engine (AMD Volume Profile Sweeps) ──
            strat_marker = None
            bar_eval = {
                "timestamp": ts,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": vol,
                "idx": i
            }
            detected_signals = state.strategy_detector.evaluate_candle(bar_eval, {
                "spot": c,
                "atr": atr_val,
                "rsi": rsi_val
            })
            if detected_signals:
                for sig in detected_signals:
                    setup_name = sig.setup_details.get("setup_type", sig.side)
                    # Close existing generic position to give institutional strategy trade priority
                    if state.paper_adapter.active_position is not None:
                        curr_pos = state.paper_adapter.active_position
                        if curr_pos.get("strategy") != sig.strategy_name:
                            state.paper_adapter.close_position("STRATEGY_PRIORITY", c, ts)

                    # Execute strategy order on PaperAdapter
                    pos = state.paper_adapter.open_position(
                        symbol="NIFTY 50",
                        side=sig.side,
                        price=c,
                        atr=atr_val,
                        timestamp=ts,
                        custom_target=sig.target,
                        custom_sl=sig.stop_loss,
                        strategy_name=sig.strategy_name
                    )

                    strat_marker = {
                        "time": int(ts.timestamp()),
                        "position": "belowBar" if sig.side == "CE" else "aboveBar",
                        "color": "#00f2a9" if sig.side == "CE" else "#ff3860",
                        "shape": "arrowUp" if sig.side == "CE" else "arrowDown",
                        "text": f"🎯 AMD {setup_name[:8]}",
                        "type": f"STRAT_{sig.side}"
                    }
                    state.simulation_markers.append(strat_marker)

            # ── 4. Broadcast Real-Time Replay Packet ────────────────────────
            dyn_chain = build_option_chain_data(c)
            dyn_sugg = get_dynamic_strategy_suggestions()
            packet = {
                "type": "SIMULATION_TICK",
                "spot": round(c, 2),
                "candle": candle_entry,
                "marker": strat_marker or entry_marker or exit_marker,
                "prediction": state.prediction,
                "option_chain": dyn_chain,
                "active_position": state.paper_adapter.active_position,
                "capital": round(state.paper_adapter.capital, 2),
                "progress": state.simulation_progress,
                "strategy_suggestions": dyn_sugg,
                "strategy_count": len(dyn_sugg)
            }
            await broadcast_packet(packet)
            await asyncio.sleep(bar_delay)

        if state.simulation_run_id == run_id:
            state.simulation_active = False
            state.simulation_progress["active"] = False
            print(f"Simulation Replay [Run #{run_id}]: Session completed for {sim_date}.", flush=True)

    except Exception as e:
        if state.simulation_run_id == run_id:
            print(f"Simulation Replay Error [Run #{run_id}]: {e}", flush=True)
            state.simulation_active = False
            state.simulation_progress["active"] = False


# ── WebSocket Real-Time Stream ───────────────────────────────────────────────

@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    if ws.query_params.get("consumer") == "self_engine":
        await self_engine_feed_websocket(ws)
        return
    await ws.accept()
    state.active_websockets.append(ws)
    try:
        await ws.send_json({"type": "INIT", "mode": state.mode, "spot": state.current_spot})
        while True:
            msg = await ws.receive_text()
            data = json.loads(msg)
            if data.get("type") == "PING":
                await ws.send_json({"type": "PONG"})
    except WebSocketDisconnect:
        if ws in state.active_websockets:
            state.active_websockets.remove(ws)
    except Exception:
        if ws in state.active_websockets:
            state.active_websockets.remove(ws)


_self_engine_feed_clients: Dict[WebSocket, set] = {}
_self_engine_oc_cache: Dict[str, Any] = {"ts": 0.0, "by_key": {}}


def _query_self_engine_option_chain() -> Dict[tuple, Dict[str, Any]]:
    """Read latest NIFTY option_chain quotes from TimescaleDB (collector fallback)."""
    out: Dict[tuple, Dict[str, Any]] = {}
    with state.db_engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT DISTINCT ON (strike, option_type)
                   symbol, expiry, strike, option_type, ltp,
                   bid_price, ask_price, volume, oi, oi_change,
                   iv, delta, gamma, theta, vega,
                   (timestamp AT TIME ZONE 'Asia/Kolkata') AS ts
            FROM option_chain
            WHERE underlying = 'NIFTY'
              AND timestamp >= NOW() - INTERVAL '2 minutes'
              AND option_type IN ('CE', 'PE')
              AND ltp > 0
            ORDER BY strike, option_type, timestamp DESC
        """)).fetchall()
    for r in rows:
        side = "CALL" if str(r[3]).upper() in ("CE", "CALL") else "PUT"
        strike = round(float(r[2]), 2)
        ts_val = r[15].isoformat() if hasattr(r[15], "isoformat") else str(r[15])
        out[(strike, side)] = {
            "contract": str(r[0]),
            "expiry": str(r[1]) if r[1] is not None else None,
            "strike": strike,
            "side": side,
            "ltp": float(r[4]),
            "bid_price": float(r[5]) if r[5] is not None else None,
            "ask_price": float(r[6]) if r[6] is not None else None,
            "volume": int(r[7] or 0),
            "oi": int(r[8] or 0),
            "oi_change": int(r[9] or 0),
            "iv": float(r[10]) if r[10] is not None else None,
            "delta": float(r[11]) if r[11] is not None else None,
            "gamma": float(r[12]) if r[12] is not None else None,
            "theta": float(r[13]) if r[13] is not None else None,
            "vega": float(r[14]) if r[14] is not None else None,
            "timestamp": ts_val,
            "source": "COLLECTOR_OPTION_CHAIN",
        }
    return out


async def self_engine_feed_websocket(ws: WebSocket):
    """Read-only spot + ATM options stream for the separate self_engine app."""
    await ws.accept()
    _self_engine_feed_clients[ws] = set()
    try:
        await ws.send_json({"type": "SELF_ENGINE_INIT", "spot": round(state.current_spot, 2),
                            "timestamp": datetime.now().isoformat()})
        while True:
            message = json.loads(await ws.receive_text())
            action = str(message.get("type") or "").upper()
            contract = str(message.get("contract") or "").strip()
            if action == "PING":
                await ws.send_json({"type": "PONG"})
            elif action == "REQUEST_ACTIVE_OPTION" and contract:
                _self_engine_feed_clients[ws].clear()
                _self_engine_feed_clients[ws].add(contract)
                await ws.send_json({"type": "OPTION_SUBSCRIBED", "contract": contract})
            elif action == "STOP_ACTIVE_OPTION" and contract:
                _self_engine_feed_clients[ws].discard(contract)
                await ws.send_json({"type": "OPTION_UNSUBSCRIBED", "contract": contract})
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        print(f"SelfEngineFeedWS error: {exc}", flush=True)
    finally:
        _self_engine_feed_clients.pop(ws, None)


async def broadcast_self_engine_feed(packet: Dict[str, Any]):
    """Forward only spot, its forming candle and the ATM CE/PE rows to self_engine."""
    if not _self_engine_feed_clients or not packet.get("forming_candle"):
        return
    chain = packet.get("option_chain") or {}
    atm_rows = [dict(row) for row in chain.get("chain", []) if row.get("is_atm")]
    price_cache = get_all_live_prices()

    need_oc_fallback = any(
        "THEORETICAL" in str(r.get(f"{p}_source") or "").upper() or not r.get(f"{p}_ltp")
        for r in atm_rows for p in ("call", "put")
    ) or any(
        not (price_cache.get(c) or price_cache.get(c.upper()) or price_cache.get(c.replace(" ", "").upper()))
        for cs in _self_engine_feed_clients.values() for c in cs if c
    )
    oc_by_key: Dict[tuple, Dict[str, Any]] = _self_engine_oc_cache["by_key"]
    if need_oc_fallback and (time.time() - _self_engine_oc_cache["ts"] > 4.0):
        try:
            oc_by_key = await asyncio.to_thread(_query_self_engine_option_chain)
            _self_engine_oc_cache["by_key"] = oc_by_key
            _self_engine_oc_cache["ts"] = time.time()
        except Exception:
            pass

    for r in atm_rows:
        stk = round(float(r.get("strike") or 0), 2)
        for prefix, side in (("call", "CALL"), ("put", "PUT")):
            if "THEORETICAL" in str(r.get(f"{prefix}_source") or "").upper() or not r.get(f"{prefix}_ltp"):
                fb = oc_by_key.get((stk, side))
                if fb:
                    r[f"{prefix}_ltp"] = fb["ltp"]
                    r[f"{prefix}_source"] = fb["source"]
                    r[f"{prefix}_quote_timestamp"] = fb["timestamp"]
                    r[f"{prefix}_oi"] = fb["oi"]
                    r[f"{prefix}_volume"] = fb["volume"]
                    r[f"{prefix}_iv"] = fb["iv"]
                    if fb["delta"] is not None:
                        r[f"{prefix}_delta"] = fb["delta"]

    slim = {
        "type": "TICK_UPDATE",
        "spot": packet.get("spot"),
        "timestamp": packet.get("timestamp"),
        "forming_candle": packet.get("forming_candle"),
        "option_chain": {"underlying": chain.get("underlying", "NIFTY"),
                         "spot": chain.get("spot", packet.get("spot")),
                         "atm_strike": chain.get("atm_strike"), "expiry": chain.get("expiry"),
                         "chain": atm_rows},
    }
    dead = []
    for client in list(_self_engine_feed_clients):
        try:
            outgoing = dict(slim)
            active_contracts = _self_engine_feed_clients.get(client) or set()
            if active_contracts:
                active_contract = next(iter(active_contracts))
                active_quote = (price_cache.get(active_contract) or price_cache.get(active_contract.upper())
                                or price_cache.get(active_contract.replace(" ", "").upper()))
                if active_quote and active_quote.get("price"):
                    outgoing["active_option_quote"] = {
                        "contract": active_contract,
                        "ltp": float(active_quote["price"]),
                        "timestamp": active_quote.get("ts"),
                        "source": active_quote.get("source") or "VPS_PRICE_CACHE",
                    }
                else:
                    import re as _re
                    m = _re.search(r"(\d+)(CE|PE)$", active_contract.replace(" ", "").upper())
                    if m:
                        fb = oc_by_key.get((round(float(m.group(1)), 2), "CALL" if m.group(2) == "CE" else "PUT"))
                        if fb:
                            outgoing["active_option_quote"] = {
                                "contract": active_contract,
                                "ltp": fb["ltp"],
                                "timestamp": fb["timestamp"],
                                "source": fb["source"],
                            }
            await asyncio.wait_for(client.send_json(outgoing), timeout=0.25)
        except Exception as exc:
            print(f"broadcast_self_engine_feed error: {exc}", flush=True)
            dead.append(client)
    for client in dead:
        _self_engine_feed_clients.pop(client, None)


async def broadcast_state():
    """Broadcasts current state packet to all connected clients."""
    pos = state.paper_adapter.active_position
    unrealized_pnl = 0.0
    if pos:
        side = pos["side"]
        current_px = state.current_spot
        entry_px = pos["entry_price"]
        pts = (current_px - entry_px) if side == "CE" else (entry_px - current_px)
        unrealized_pnl = round(pts * 0.65 * pos["units"], 2)

    packet = {
        "type": "TICK_UPDATE",
        "spot": round(state.current_spot, 2),
        "prediction": state.prediction,
        "active_position": pos,
        "unrealized_pnl": unrealized_pnl,
        "capital": round(state.paper_adapter.capital, 2),
        "timestamp": datetime.now().isoformat()
    }
    await broadcast_packet(packet)


async def broadcast_packet(packet: Dict[str, Any]):
    """Low-level broadcast to WebSocket client pool with timeout protection."""
    if not state.active_websockets:
        return
    dead = []
    for ws in list(state.active_websockets):
        try:
            await asyncio.wait_for(ws.send_json(packet), timeout=0.25)
        except Exception:
            dead.append(ws)
    for ws in dead:
        if ws in state.active_websockets:
            state.active_websockets.remove(ws)


# ── Live Tick Monitor & Sub-Second Execution Broadcaster ──────────────────────

async def run_live_tick_broadcaster():
    """Continuously monitors live tick stream (from /tmp/td_live_prices.json or tick_data DB).
    1. Ingests sub-second ticks with zero lag.
    2. Dynamically aggregates and updates current forming 1-minute candle.
    3. Executes Stop Loss and Target instantly via paper_adapter.update_tick().
    4. Broadcasts real-time TICK_UPDATE packets to connected browser WebSockets.
    """
    print("LiveTickBroadcaster: Started real-time sub-second tick monitoring...", flush=True)
    last_prediction_refresh = 0.0
    last_db_query_time = 0.0
    last_err_log = 0.0
    _dbg_count = 0

    while True:
        try:
            if state.mode != "simulation":
                tick_price = None
                tick_time = None

                market_open = is_market_open_now()
                is_fresh_tick = False

                # 0. Check instantaneous in-memory price bus first (0 disk I/O, 0 DB queries, sub-microsecond)
                for sym_cand in ("NIFTY", "NIFTY 50", "NIFTY-I"):
                    bus_p = get_live_price_from_bus(sym_cand)
                    if bus_p and bus_p > 0:
                        tick_price = float(bus_p)
                        tick_time = datetime.now().isoformat()
                        is_fresh_tick = True
                        break

                # 1. Check sub-second price cache from /tmp/td_live_prices.json if bus had no spot
                if tick_price is None and os.path.exists("/tmp/td_live_prices.json"):
                    try:
                        mtime = os.path.getmtime("/tmp/td_live_prices.json")
                        if time.time() - mtime < 120:
                            with open("/tmp/td_live_prices.json", "r") as f:
                                cache = json.load(f)
                            nifty_entry = cache.get("NIFTY") or cache.get("NIFTY-I") or cache.get("NIFTY 50")
                            if nifty_entry and nifty_entry.get("price"):
                                tick_price = float(nifty_entry["price"])
                                tick_time = nifty_entry.get("ts")
                                is_fresh_tick = True
                            # ⚡ Push entire cache to in-memory bus — zero disk I/O for contract page
                            for sym, entry in cache.items():
                                if entry and entry.get("price"):
                                    push_to_price_bus(sym, float(entry["price"]), entry.get("ts"))
                    except Exception:
                        pass

                # 2. Rate-limited fallback to latest tick in TimescaleDB (at most once every 15s to prevent disk churn)
                now_s = time.time()
                if tick_price is None and (now_s - last_db_query_time > 15.0):
                    last_db_query_time = now_s
                    def _query_db_latest():
                        try:
                            with state.db_engine.connect() as conn:
                                return conn.execute(text("""
                                    SELECT timestamp, price 
                                    FROM tick_data 
                                    WHERE symbol IN ('NIFTY-I', 'NIFTY 50')
                                      AND timestamp >= NOW() - INTERVAL '1 day'
                                    ORDER BY timestamp DESC 
                                    LIMIT 1
                                """)).fetchone()
                        except Exception:
                            return None
                    try:
                        row = await asyncio.to_thread(_query_db_latest)
                        if row and row[1]:
                            tick_time = str(row[0])
                            tick_price = float(row[1])
                            db_ts = row[0]
                            if hasattr(db_ts, "timestamp") and abs(time.time() - db_ts.timestamp()) < 120:
                                is_fresh_tick = True
                    except Exception:
                        pass

                if tick_price is not None and tick_price > 0:
                    state.current_spot = tick_price
                    now = datetime.now()
                    now_min = now.replace(second=0, microsecond=0)
                    now_min_ts = int(now_min.timestamp())

                    # Maintain forming candle ONLY during active market hours with fresh ticks
                    if market_open and is_fresh_tick:
                        if state.forming_candle is None or state.forming_candle["time"] != now_min_ts:
                            if state.forming_candle is not None:
                                closed_bar = dict(state.forming_candle)
                                closed_bar["timestamp"] = datetime.fromtimestamp(closed_bar["time"])
                                closed_bar["atr"] = state.current_atr or 20.0
                                try:
                                    state.strategy_detector.evaluate_candle_parallel(closed_bar)
                                except Exception:
                                    pass
                                try:
                                    await asyncio.to_thread(compute_live_market_prediction)
                                    last_prediction_refresh = time.time()
                                except Exception:
                                    pass

                            state.forming_candle = {
                                "time": now_min_ts,
                                "open": tick_price,
                                "high": tick_price,
                                "low": tick_price,
                                "close": tick_price,
                                "volume": 0
                            }
                        else:
                            state.forming_candle["high"] = max(state.forming_candle["high"], tick_price)
                            state.forming_candle["low"] = min(state.forming_candle["low"], tick_price)
                            state.forming_candle["close"] = tick_price

                        # Periodic refresh of technical prediction every 15 seconds during live market
                        if time.time() - last_prediction_refresh > 15.0:
                            try:
                                compute_live_market_prediction()
                                last_prediction_refresh = time.time()
                            except Exception:
                                pass
                    else:
                        state.forming_candle = None

                    # Sub-second position monitoring: check SL / Target immediately!
                    exit_marker = None
                    if state.paper_adapter.active_position is not None:
                        exit_rec = state.paper_adapter.update_tick({
                            "last_price": tick_price,
                            "timestamp": now
                        })
                        if exit_rec is not None:
                            if state.mode != "simulation":
                                state.save_paper_state()
                            is_win = exit_rec.get("is_win", False)
                            exit_marker = {
                                "time": now_min_ts,
                                "position": "aboveBar" if is_win else "belowBar",
                                "color": "#00d2ff" if is_win else "#ff3860",
                                "shape": "flag",
                                "text": f"{'★ TGT' if is_win else '✖ SL'} {exit_rec.get('net_pnl_inr', 0):+,.0f}",
                                "type": "EXIT_TARGET" if is_win else "EXIT_SL"
                            }

                    # Broadcast instant tick packet to active browser WebSockets
                    pos = state.paper_adapter.active_position
                    unrealized_pnl = 0.0
                    if pos:
                        side = pos["side"]
                        pts = (tick_price - pos["entry_price"]) if side == "CE" else (pos["entry_price"] - tick_price)
                        unrealized_pnl = round(pts * 0.65 * pos["units"], 2)

                    if state.mode == "simulation" or is_market_open_now():
                        dyn_pred = update_dynamic_prediction(tick_price, state.current_atr or 20.0, state.current_rsi or 50.0, state.current_vwap or tick_price)
                        dyn_sugg = get_dynamic_strategy_suggestions()
                    else:
                        dyn_pred = {
                            "active": False,
                            "status": "MARKET_CLOSED",
                            "message": "Market is closed. Real-time AI suggestions resume at 09:15 AM IST.",
                            "suggested_strike": None,
                            "direction": None,
                            "bias": "MARKET CLOSED",
                            "confidence_pct": 0,
                            "model_1_score": 0.0,
                            "model_2_status": "IDLE",
                            "entry_range": "--",
                            "entry_premium": 0,
                            "target_premium": 0,
                            "stop_loss_premium": 0,
                            "expected_gain_pct": 0,
                            "max_risk_pct": 0,
                            "timestamp": now.isoformat(),
                            "spot": round(tick_price, 2)
                        }
                        dyn_sugg = []
                        state.prediction = dyn_pred

                    dyn_chain = build_option_chain_data(tick_price)
                    packet = {
                        "type": "TICK_UPDATE",
                        "spot": round(tick_price, 2),
                        "forming_candle": state.forming_candle,
                        "marker": exit_marker,
                        "active_position": pos,
                        "unrealized_pnl": unrealized_pnl,
                        "capital": round(state.paper_adapter.capital, 2),
                        "prediction": dyn_pred,
                        "option_chain": dyn_chain,
                        "strategy_suggestions": dyn_sugg,
                        "strategy_count": len(dyn_sugg),
                        "timestamp": now.isoformat()
                    }
                    await broadcast_packet(packet)
                    await broadcast_self_engine_feed(packet)
                    if _dbg_count < 3:
                        _dbg_count += 1
                        print(f"LiveTickBroadcaster OK #{_dbg_count}: spot={tick_price} fc={bool(state.forming_candle)} clients={len(_self_engine_feed_clients)}", flush=True)

                    # ⚡ Immediately push to contract WS clients (zero waiting for contract loop)
                    if market_open and is_fresh_tick:
                        try:
                            c_symbols = get_all_subscribed_symbols()
                            if c_symbols:
                                _now_iso = now.isoformat()
                                for c_sym in c_symbols:
                                    c_entry = cache.get(c_sym) or cache.get(c_sym.upper())
                                    if not c_entry or not c_entry.get("price"):
                                        continue
                                    c_ltp = float(c_entry["price"])
                                    c_fc = update_forming_candle(c_sym, c_ltp)
                                    c_clients = get_contract_clients(c_sym)
                                    if not c_clients:
                                        continue
                                    c_packet = {
                                        "type": "CONTRACT_TICK",
                                        "symbol": c_sym,
                                        "ltp": round(c_ltp, 2),
                                        "forming_candle": c_fc,
                                        "timestamp": _now_iso,
                                    }
                                    _dead = []
                                    for _ws in c_clients:
                                        try:
                                            await asyncio.wait_for(_ws.send_json(c_packet), timeout=0.1)
                                        except Exception:
                                            _dead.append(_ws)
                                    for _ws in _dead:
                                        unregister_contract_client(c_sym, _ws)
                        except Exception:
                            pass

        except Exception as exc:
            if time.time() - last_err_log > 10.0:
                last_err_log = time.time()
                import traceback
                print(f"LiveTickBroadcaster error: {exc}\n{traceback.format_exc()}", flush=True)

        await asyncio.sleep(0.5)


async def run_collector_supervisor():
    """Continuously monitors and supervises the 24/7 Market & Option Chain collector daemon.
    Automatically starts trading_engine.collectors.market_collector if not running.
    """
    print("CollectorSupervisor: Started background market & option chain collector monitor...", flush=True)
    project_root = Path(__file__).resolve().parent.parent.parent

    while True:
        try:
            import subprocess
            # Check if market_collector daemon is running
            res = subprocess.run(["pgrep", "-f", "trading_engine.collectors.market_collector"], capture_output=True, text=True)
            collector_running = bool(res.stdout.strip())

            if not collector_running:
                # Check if managed by systemd or needs manual launch
                import shutil
                systemd_active = False
                if shutil.which("systemctl"):
                    try:
                        res_systemd = subprocess.run(["systemctl", "is-active", "quant-collector"], capture_output=True, text=True)
                        systemd_active = (res_systemd.stdout.strip() == "active")
                    except Exception:
                        systemd_active = False

                if not systemd_active:
                    print("CollectorSupervisor: market_collector daemon is not running. Launching background worker...", flush=True)
                    subprocess.Popen(
                        [sys.executable, "-m", "trading_engine.collectors.market_collector"],
                        cwd=str(project_root),
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True
                    )
                    print("CollectorSupervisor: market_collector successfully launched!", flush=True)

        except Exception as err:
            print(f"CollectorSupervisor error: {err}", flush=True)

        await asyncio.sleep(60)


async def run_tunnel_supervisor():
    """
    Spawns Cloudflare Tunnel in background and automatically dispatches public URL to Telegram.
    Runs self-healing loop: if tunnel changes or restarts, sends new URL to Telegram.
    """
    try:
        import sys
        engine_dir = str(Path(__file__).resolve().parent.parent)
        if engine_dir not in sys.path:
            sys.path.insert(0, engine_dir)
        from trading_engine.tunnel_pipeline import TunnelPipeline
        pipeline = TunnelPipeline(target_port=8080)
        state.tunnel_pipeline = pipeline

        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, pipeline.run_forever)
    except Exception as e:
        print(f"TunnelSupervisor: Error running tunnel pipeline: {e}", flush=True)


@app.on_event("startup")
async def on_startup():
    global _server_event_loop
    _server_event_loop = asyncio.get_running_loop()
    try:
        compute_live_market_prediction()
    except Exception as e:
        print(f"Startup: Error computing initial prediction: {e}", flush=True)
    state.tick_broadcaster_task = asyncio.create_task(run_live_tick_broadcaster())
    state.collector_supervisor_task = asyncio.create_task(run_collector_supervisor())
    asyncio.create_task(run_contract_tick_broadcaster())
    asyncio.create_task(run_broker_websocket_stream())
    asyncio.create_task(run_broker_subscription_manager())
    asyncio.create_task(run_active_position_quote_watchdog())
    asyncio.create_task(run_tick_db_writer())
    asyncio.create_task(run_depth_db_writer())
    asyncio.create_task(run_screener_scheduler())
    if os.getenv("ENABLE_CLOUDFLARE_TUNNEL", "0").lower() in ("1", "true", "yes"):
        state.tunnel_task = asyncio.create_task(run_tunnel_supervisor())
    from trading_engine.execution.autonomous_runner import autonomous_runner
    state.autonomous_runner_task = asyncio.create_task(autonomous_runner.run_loop())
    try:
        from trading_engine.adapters.kite_adapter import default_kite_adapter
        from trading_engine.adapters.breeze_adapter import default_breeze_adapter
        _sync_daemon_broker_adapters()
        for name, adapter in (("KITE", default_kite_adapter), ("BREEZE", default_breeze_adapter)):
            try:
                if adapter.is_configured():
                    await asyncio.to_thread(adapter.connect)
                    if adapter.is_connected:
                        await asyncio.to_thread(adapter.start_websocket, on_broker_websocket_tick)
            except Exception as b_err:
                print(f"Startup: Error connecting {name} adapter: {b_err}", flush=True)

        try:
            from trading_engine.live_engine.live_trade_daemon import live_trade_daemon
            from trading_engine.live_engine.paper_trade_daemon import paper_daemon
            await asyncio.to_thread(live_trade_daemon.sync_broker_data, force=True)
            from trading_engine.core.trading_rules import sync_shared_indices_quotes
            await asyncio.to_thread(sync_shared_indices_quotes, [paper_daemon.indices, live_trade_daemon.indices])
        except Exception as sync_err:
            print(f"Startup: Error synchronizing live broker funds: {sync_err}", flush=True)
    except Exception as e:
        print(f"Startup: Error initializing hybrid broker adapters: {e}", flush=True)


@app.on_event("shutdown")
async def on_shutdown():
    try:
        from trading_engine.adapters.breeze_adapter import default_breeze_adapter
        default_breeze_adapter.reset()
    except Exception:
        pass
    if hasattr(state, "tunnel_pipeline") and state.tunnel_pipeline:
        try:
            state.tunnel_pipeline.stop()
        except Exception:
            pass




# ── Static UI Mounting & 2FA Gate ──────────────────────────────────────────────

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

@app.get("/")
@app.get("/index.html")
async def serve_index(request: Request):
    token = extract_session_token(request)
    if not validate_session(token):
        return FileResponse(
            STATIC_DIR / "auth_login.html",
            headers={
                "Cache-Control": "public, max-age=0, must-revalidate",
            }
        )
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={
            "Cache-Control": "public, max-age=0, must-revalidate",
        }
    )


# ── 2FA Authentication Endpoints ──────────────────────────────────────────

@app.post("/api/auth/login")
async def api_auth_login(request: Request, payload: Dict[str, Any] = Body(...)):
    pin = payload.get("pin", "")
    code = payload.get("code") or payload.get("totp_code") or ""
    ok, msg = verify_credentials(pin, code)
    if not ok:
        return JSONResponse(status_code=401, content={"status": "error", "error": msg})

    user_agent = request.headers.get("user-agent", "")
    client_ip = request.client.host if request.client else ""
    token = create_session(user_agent=user_agent, client_ip=client_ip)

    response = JSONResponse(content={"status": "ok", "token": token, "message": "2FA Authenticated"})
    response.set_cookie(
        key="quant_session",
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=False
    )
    return response


@app.get("/api/auth/setup")
async def api_auth_setup():
    secret = get_or_create_totp_secret()
    uri = get_totp_uri(secret)
    qr_svg = generate_qr_svg(secret)
    return {
        "secret": secret,
        "uri": uri,
        "qr_svg": qr_svg
    }


@app.get("/api/auth/status")
async def api_auth_status(request: Request):
    token = extract_session_token(request)
    return {"authenticated": validate_session(token)}


@app.post("/api/auth/logout")
async def api_auth_logout(request: Request):
    token = extract_session_token(request)
    revoke_session(token)
    response = JSONResponse(content={"status": "ok", "message": "Logged out"})
    response.delete_cookie(key="quant_session")
    return response


@app.post("/api/auth/change-pin")
async def api_auth_change_pin(request: Request, payload: Dict[str, Any] = Body(...)):
    token = extract_session_token(request)
    if not validate_session(token):
        raise HTTPException(status_code=401, detail="Unauthorized")
    new_pin = str(payload.get("new_pin", "")).strip()
    if len(new_pin) < 4:
        raise HTTPException(status_code=400, detail="New PIN must be at least 4 characters")
    set_master_pin(new_pin)
    return {"status": "ok", "message": "Master PIN updated successfully"}

@app.get("/contract")
@app.get("/contract.html")
async def serve_contract():
    return FileResponse(
        STATIC_DIR / "contract.html",
        headers={
            "Cache-Control": "public, max-age=0, must-revalidate",
        }
    )


EXTENSION_WEBVIEW_DIR = PROJECT_ROOT / "extensions" / "quant-studio" / "src" / "webview"
if EXTENSION_WEBVIEW_DIR.exists():
    app.mount("/extension", StaticFiles(directory=str(EXTENSION_WEBVIEW_DIR)), name="extension")

@app.get("/quant-studio")
async def serve_quant_studio():
    chart_file = EXTENSION_WEBVIEW_DIR / "chart.html"
    if chart_file.exists():
        html = chart_file.read_text(encoding="utf-8")
        html = html.replace("{{LIGHTWEIGHT_CHARTS_URI}}", "/extension/lightweight-charts.standalone.production.js")
        html = html.replace("{{CHART_VIEW_URI}}", "/extension/chart_view.js")
        return HTMLResponse(
            html,
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0",
            }
        )
    raise HTTPException(status_code=404, detail="Quant Studio chart.html not found")


# ── Mount Indicator Studio Router ──
try:
    from trading_engine.web.studio_router import studio_router
    app.include_router(studio_router)
    print("Indicator Studio & Dynamic Hot-Reload Router mounted successfully.", flush=True)
except Exception as _e:
    import traceback
    print(f"Failed to mount Indicator Studio router: {_e}", flush=True)
    traceback.print_exc()

# ── Mount 3-Layer Quant Architecture Router (Quant Core, Backtest Engine, Live Engine) ──
try:
    from trading_engine.web.quant_router import quant_router
    app.include_router(quant_router)
    print("3-Layer Quant Architecture Router mounted successfully.", flush=True)
except Exception as _e:
    import traceback
    print(f"Failed to mount Quant Architecture router: {_e}", flush=True)
    traceback.print_exc()


# ── Contract Analysis Page APIs ───────────────────────────────────────────────




@app.get("/api/contracts/expiries")
async def contract_expiries(underlying: str = Query("NIFTY")):
    """Return available future option expiry dates for the given underlying."""
    expiries = await asyncio.to_thread(get_available_expiries, underlying=underlying)
    return {
        "underlying": underlying.upper(),
        "total": len(expiries),
        "expiries": expiries,
    }


@app.get("/api/contracts/option_chain")
async def contract_option_chain(
    underlying: str = Query("NIFTY"),
    expiry: Optional[str] = Query(None)
):
    und_upper = underlying.strip().upper()
    spot = await asyncio.to_thread(resolve_spot_price, und_upper, expiry=expiry)
    data = await asyncio.to_thread(get_option_chain_data, underlying=und_upper, expiry=expiry, spot_price=spot)
    return data


@app.get("/api/contracts/search")
async def contract_search(
    q: str = Query("", min_length=0),
    expiry: Optional[str] = Query(None),
    limit: int = Query(15, ge=1, le=50)
):
    """Fuzzy-search contracts from active Kite instruments + symbol_master."""
    if not q or not q.strip():
        return {"query": q, "total_matches": 0, "results": []}
    results = search_contracts(q.strip(), expiry=expiry, limit=limit, db_engine=state.db_engine)
    return {
        "query": q,
        "expiry": expiry,
        "total_matches": len(results),
        "results": results,
    }


@app.get("/api/contracts/candles")
async def contract_candles(
    symbol: str = Query(..., min_length=1),
    date: Optional[str] = Query(None),
):
    """
    Return 1-minute candles for the given contract symbol.
    If market is closed (weekend, holiday, pre-market) or today has 0 candles:
    Automatically returns the last available trading day's data!
    """
    try:
        res = await asyncio.to_thread(fetch_contract_candles, symbol, date, state.db_engine)
        # Fast non-blocking quote from in-memory price bus
        ltp = get_live_ltp(symbol)
        res["quote"] = {"symbol": symbol, "ltp": ltp} if ltp else None
        return res
    except Exception as e:
        print(f"contract_candles error for {symbol}: {e}", flush=True)
        return {
            "symbol": symbol,
            "date": get_today_str(),
            "is_last_day_data": False,
            "market_status": "ERROR",
            "num_candles": 0,
            "candles": [],
            "error": str(e),
        }


@app.get("/api/contracts/quote")
async def contract_quote(symbol: str = Query(...)):
    """Fetch live bid/offer depth, order flow ratio, volume, and OI."""
    q = get_contract_quote(symbol)
    return q or {"symbol": symbol, "error": "Quote not available"}


USER_INDICATORS_FILE = PROJECT_ROOT / "data" / "user_tv_indicators.json"


@app.get("/api/user/indicators")
async def get_user_indicators():
    """Fetch saved TradingView Pine Script indicators and preset defaults."""
    try:
        if USER_INDICATORS_FILE.exists():
            with open(USER_INDICATORS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data
    except Exception as e:
        print(f"Error reading user indicators: {e}", flush=True)

    # Return default preset structure
    return {
        "status": "ok",
        "active_preset": "algoalpha_breakout_channels",
        "enabled": True,
        "target": "both",
        "indicators": {
            "algoalpha_breakout_channels": {
                "id": "algoalpha_breakout_channels",
                "name": "Smart Money Breakout Channels [AlgoAlpha]",
                "enabled": True,
                "target": "both",
                "inputs": {
                    "length_": 100,
                    "length": 14,
                    "overlap": False,
                    "strong": True,
                    "shw_vol": True,
                    "vol_mode": "Comparison",
                    "vol_scale": 0.5,
                    "green": "#00ffbb",
                    "red": "#ff1100"
                }
            }
        }
    }


@app.post("/api/user/indicators")
async def save_user_indicators(req: Request):
    """Persist user indicators and settings to disk for cross-device sync."""
    try:
        payload = await req.json()
        USER_INDICATORS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(USER_INDICATORS_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        return {"status": "ok", "message": "Indicators synced successfully"}
    except Exception as e:
        print(f"Error saving user indicators: {e}", flush=True)
        raise HTTPException(status_code=500, detail=str(e))


@app.websocket("/ws/contracts")
async def contract_ws_endpoint(websocket: WebSocket, symbol: str = Query(...)):
    """
    Dedicated WebSocket for contract live tick streaming.
    Broadcasts CONTRACT_TICK packets with LTP, forming candle, and session OHLC.
    """
    await websocket.accept()
    register_contract_client(symbol, websocket)
    print(f"ContractWS: Client connected for {symbol}", flush=True)

    # Immediately subscribe on both Kite & Breeze (don't wait 5s for background loop)
    try:
        from trading_engine.adapters.kite_adapter import default_kite_adapter
        from trading_engine.adapters.breeze_adapter import default_breeze_adapter
        for _adp in (default_kite_adapter, default_breeze_adapter):
            _ws_ok = _adp.is_ws_alive() if hasattr(_adp, "is_ws_alive") else bool(getattr(_adp, "ws_connected", False))
            if getattr(_adp, "is_connected", False) and _ws_ok:
                asyncio.create_task(asyncio.to_thread(_adp.subscribe_feeds, symbol))
    except Exception:
        pass

    try:
        # 1. Provide immediate initial tick to client upon connect
        ltp = get_live_ltp(symbol)
        if not ltp:
            q = await asyncio.to_thread(get_contract_quote, symbol)
            if q and (q.get("ltp") or q.get("last_price")):
                ltp = float(q.get("ltp") or q.get("last_price"))
                push_to_price_bus(symbol, ltp, q.get("timestamp"))
                enqueue_tick_for_db(symbol, ltp, int(q.get("volume", 0) or 0), int(q.get("oi", 0) or 0))

        fc = get_forming_candle(symbol) or (update_forming_candle(symbol, ltp) if ltp else None)
        if ltp:
            await websocket.send_json({
                "type": "CONTRACT_TICK",
                "symbol": symbol,
                "ltp": round(ltp, 2),
                "forming_candle": fc,
                "timestamp": datetime.now().isoformat(),
            })

        while True:
            try:
                raw = await asyncio.wait_for(websocket.receive_text(), timeout=30)
                msg = json.loads(raw)
                if msg.get("type") == "PING":
                    await websocket.send_json({"type": "PONG"})
            except asyncio.TimeoutError:
                # Send keepalive heartbeat with latest LTP
                ltp = get_live_ltp(symbol)
                fc = get_forming_candle(symbol)
                if ltp:
                    fc_updated = update_forming_candle(symbol, ltp) if ltp else fc
                    await websocket.send_json({
                        "type": "CONTRACT_TICK",
                        "symbol": symbol,
                        "ltp": round(ltp, 2),
                        "forming_candle": fc_updated,
                        "timestamp": datetime.now().isoformat(),
                    })
            except WebSocketDisconnect:
                break

    except Exception as e:
        print(f"ContractWS error for {symbol}: {e}", flush=True)
    finally:
        unregister_contract_client(symbol, websocket)
        print(f"ContractWS: Client disconnected for {symbol}", flush=True)


@app.post("/api/events/trend_signal")
async def api_post_trend_signal(payload: Dict[str, Any] = Body(...)):
    """
    Zero-latency Event Trigger endpoint for trend signals (from SMF Cloud or technical models).
    1. Persists event to TimescaleDB `trend_events` table.
    2. Dispatches real-time Telegram alert.
    3. Broadcasts WebSocket notification to connected UI clients.
    4. Invokes extensible `on_trend_signal_triggered` hook for automated trading contract selection.
    """
    symbol = payload.get("symbol", "NIFTY")
    direction = payload.get("direction", "BUY").upper()
    price = float(payload.get("price", 0.0) or state.current_spot or 0.0)
    strategy = payload.get("strategy", "SMF_CLOUD")
    timeframe = payload.get("timeframe", "1m")
    market_regime = payload.get("market_regime")
    details = payload.get("details", {})

    event = record_trend_event(
        symbol=symbol,
        direction=direction,
        price=price,
        strategy=strategy,
        timeframe=timeframe,
        market_regime=market_regime,
        details=details,
        db_engine=state.db_engine,
        send_telegram=True,
    )

    try:
        await broadcast_packet({
            "type": "TREND_SIGNAL_NOTIFICATION",
            "event": event
        })
    except Exception:
        pass

    return {"status": "success", "event": event}


@app.get("/api/events/trend_signals")
async def api_get_trend_signals(limit: int = Query(50, ge=1, le=200)):
    """Return recent trend signal events from TimescaleDB."""
    events = get_recent_trend_events(limit=limit, db_engine=state.db_engine)
    return {"total": len(events), "events": events}


@app.post("/api/events/order_execution")
async def api_post_order_execution(payload: Dict[str, Any] = Body(...)):
    """
    Zero-latency live order / target execution endpoint.
    Triggered instantaneously on tick arrival when target or stop condition is met.
    1. Logs execution with microsecond timestamp.
    2. If active paper/live position exists, triggers immediate close/partial fill.
    3. Broadcasts WebSocket execution notification to all connected clients.
    4. Ready for direct broker API routing (Zerodha / Shoonya / Finvasia / Angel).
    """
    symbol = payload.get("symbol", "NIFTY")
    action = payload.get("action", "TARGET_HIT")
    target_level = payload.get("target_level", "TARGET")
    target_price = float(payload.get("target_price", 0.0) or 0.0)
    exec_price = float(payload.get("execution_price", 0.0) or target_price)
    ts = payload.get("timestamp") or datetime.now().isoformat()
    details = payload.get("details", {})

    print(f"⚡ [LIVE TICK EXECUTION] {symbol} {action} ({target_level}) @ ₹{exec_price:.2f} (Target: ₹{target_price:.2f})", flush=True)

    # 1. Close or update active paper adapter position if matched
    exit_rec = None
    if state.paper_adapter.active_position is not None:
        try:
            exit_rec = state.paper_adapter.close_position(
                reason=action,
                exit_price=exec_price,
                timestamp=datetime.now()
            )
            if state.mode != "simulation":
                state.save_paper_state()
        except Exception as e:
            print(f"OrderExecution: Error closing paper position: {e}", flush=True)

    # 2. Record to TimescaleDB as an executed event
    try:
        record_trend_event(
            symbol=symbol,
            direction="EXIT",
            price=exec_price,
            strategy="LIVE_TICK_EXECUTION",
            timeframe="tick",
            market_regime="EXIT",
            details={
                "action": action,
                "target_level": target_level,
                "target_price": target_price,
                "execution_price": exec_price,
                "slippage": round(exec_price - target_price, 2) if target_price > 0 else 0.0,
                **details
            },
            db_engine=state.db_engine,
            send_telegram=True,
        )
    except Exception as e:
        print(f"OrderExecution: DB logging error: {e}", flush=True)

    # 3. Broadcast instant execution packet to WebSockets
    packet = {
        "type": "ORDER_EXECUTION_NOTIFICATION",
        "symbol": symbol,
        "action": action,
        "target_level": target_level,
        "target_price": target_price,
        "execution_price": exec_price,
        "timestamp": ts,
        "exit_record": exit_rec,
    }
    try:
        await broadcast_packet(packet)
    except Exception:
        pass

    return {
        "status": "executed",
        "action": action,
        "symbol": symbol,
        "execution_price": exec_price,
        "timestamp": ts,
        "exit_record": exit_rec
    }


@app.get("/api/vault/kite-status")
async def get_kite_vault_status():
    """
    Returns configuration status of Kite API credentials in KeyVault.
    Values are NEVER returned to the client to ensure zero leakage.
    """
    from trading_engine.core.keyvault import get_kite_credentials
    creds = get_kite_credentials()
    return {
        "status": "ok",
        "configured": creds.is_configured,
        "api_key_set": bool(creds.api_key),
        "access_token_set": bool(creds.access_token)
    }


@app.get("/api/system/footer-metrics")
async def get_system_footer_metrics():
    """
    Returns real-time telemetry metrics for the desktop footer bar:
    - Zerodha Kite API calls & limit
    - ICICI Breeze API calls & limit
    - Gemini AI API calls & limit
    - CPU Load % & RAM Usage
    - Active Live Trade floating P&L
    """
    from trading_engine.core.telemetry_manager import telemetry_manager
    return telemetry_manager.get_full_footer_metrics()



@app.get("/api/vault/broker-status")
async def get_broker_vault_status():
    """
    Returns unified configuration and live session/WebSocket status for BOTH
    Zerodha Kite and ICICI Direct Breeze, plus hybrid feed/execution routing.
    Credentials values are NEVER returned.
    """
    from trading_engine.core.credentials import SecretKey
    from trading_engine.core.keyvault import (
        get_secret,
        get_kite_credentials,
        get_breeze_credentials,
    )
    from trading_engine.adapters.broker_router import get_routing_config, can_switch_trading_broker, get_trading_locks
    from trading_engine.adapters.kite_adapter import default_kite_adapter
    from trading_engine.adapters.breeze_adapter import default_breeze_adapter

    active_broker = (get_secret(SecretKey.ACTIVE_BROKER) or "kite").strip().lower()
    kite_creds = get_kite_credentials()
    breeze_creds = get_breeze_credentials()
    routing = get_routing_config()
    can_switch, switch_reason, active_list = can_switch_trading_broker(
        live_daemon=live_trade_daemon,
        paper_daemon=paper_daemon,
    )
    trading_locks = get_trading_locks(
        live_daemon=live_trade_daemon,
        paper_daemon=paper_daemon,
    )

    return {
        "status": "ok",
        "active_broker": active_broker,
        "routing": routing,
        "trading_lock": {
            "can_switch": can_switch,
            "reason": switch_reason,
            "active_trades": active_list,
        },
        "trading_locks": trading_locks,
        "kite": {
            "configured": kite_creds.is_configured,
            "connected": bool(getattr(default_kite_adapter, "is_connected", False)),
            "ws_connected": bool(getattr(default_kite_adapter, "ws_connected", False)),
            "user_name": getattr(default_kite_adapter, "user_name", "") or "",
            "api_key_set": bool(kite_creds.api_key),
            "access_token_set": bool(kite_creds.access_token),
        },
        "breeze": {
            "configured": breeze_creds.is_configured,
            "connected": bool(getattr(default_breeze_adapter, "is_connected", False)),
            "ws_connected": bool(getattr(default_breeze_adapter, "ws_connected", False)),
            "autologin_ready": breeze_creds.is_autologin_ready,
            "api_key_set": bool(breeze_creds.api_key),
            "api_secret_set": bool(breeze_creds.api_secret),
            "session_token_set": bool(breeze_creds.session_token),
            "user_id_set": bool(breeze_creds.user_id),
            "totp_key_set": bool(breeze_creds.totp_key),
        },
    }


@app.post("/api/vault/kite-credentials")
async def update_kite_vault_credentials(payload: Dict[str, Any] = Body(...)):
    """
    Directly encrypts and persists Kite API credentials into the hardware/OS KeyVault.
    Hot-reloads the Kite client in memory with zero downtime.
    Credentials are NEVER logged or echoed in responses.
    """
    api_key = str(payload.get("api_key", "")).strip()
    access_token = str(payload.get("access_token", "")).strip()

    if not api_key:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Kite API Key cannot be empty."})
    if not access_token:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Kite Access Token cannot be empty."})

    from trading_engine.core.credentials import SecretKey
    from trading_engine.core.keyvault import get_secret, set_kite_credentials, set_secret
    set_kite_credentials(api_key=api_key, access_token=access_token)
    if not get_secret(SecretKey.ACTIVE_BROKER):
        set_secret(SecretKey.ACTIVE_BROKER, "kite")

    try:
        _cdm.reset_kite()
        _cdm._get_kite()
    except Exception as e:
        print(f"Server: Error reloading Kite client: {e}", flush=True)

    try:
        from trading_engine.adapters.kite_adapter import default_kite_adapter
        default_kite_adapter.reset()
        default_kite_adapter.connect()
        _sync_daemon_broker_adapters()
        if default_kite_adapter.is_connected:
            default_kite_adapter.start_websocket(on_broker_websocket_tick)
    except Exception as e:
        print(f"Server: Error starting Kite adapter on credentials update: {e}", flush=True)

    return {
        "status": "success",
        "message": "Kite credentials encrypted and saved to KeyVault. Kite live stream activated."
    }


@app.post("/api/vault/breeze-credentials")
async def update_breeze_vault_credentials(payload: Dict[str, Any] = Body(...)):
    """
    Encrypts and persists ICICI Direct Breeze credentials into the KeyVault.
    Hot-reloads the Breeze client in memory with zero downtime.
    """
    api_key = str(payload.get("api_key", "")).strip()
    api_secret = str(payload.get("api_secret", "")).strip()
    session_token = str(payload.get("session_token", "")).strip()

    if not api_key:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Breeze API Key cannot be empty."})
    if not api_secret:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Breeze API Secret cannot be empty."})
    if not session_token:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Breeze Session Token cannot be empty."})

    from trading_engine.core.keyvault import set_breeze_credentials
    set_breeze_credentials(api_key=api_key, api_secret=api_secret, session_token=session_token)

    try:
        from trading_engine.adapters.breeze_adapter import default_breeze_adapter
        default_breeze_adapter.reset()
        default_breeze_adapter.connect()
        _sync_daemon_broker_adapters(get_active_broker_adapter())
    except Exception as e:
        print(f"Server: Error reloading Breeze client: {e}", flush=True)

    return {
        "status": "success",
        "message": "ICICI Direct Breeze credentials encrypted and saved to KeyVault. Live client reloaded."
    }


@app.post("/api/vault/breeze-autologin-credentials")
async def update_breeze_autologin_vault_credentials(payload: Dict[str, Any] = Body(...)):
    """
    Encrypts and persists full Zero-Touch ICICI Direct Breeze credentials (API Key, Secret, User ID, Password, TOTP Secret)
    into the KeyVault. Optionally triggers immediate auto-login.
    """
    api_key = str(payload.get("api_key", "")).strip()
    api_secret = str(payload.get("api_secret", "")).strip()
    user_id = str(payload.get("user_id", "")).strip()
    password = str(payload.get("password", "")).strip()
    totp_key = str(payload.get("totp_key", "")).strip().replace(" ", "").upper()
    trigger_now = bool(payload.get("trigger_now", True))

    from trading_engine.core.keyvault import set_breeze_credentials
    set_breeze_credentials(
        api_key=api_key or None,
        api_secret=api_secret or None,
        user_id=user_id or None,
        password=password or None,
        totp_key=totp_key or None
    )

    result = {
        "status": "success",
        "message": "Breeze Zero-Touch credentials encrypted and stored in KeyVault."
    }

    if trigger_now:
        import asyncio
        from trading_engine.adapters.breeze_autologin import BreezeAutoLogin
        auto = BreezeAutoLogin()
        prereq = auto.check_prerequisites()
        if prereq["success"]:
            loop = asyncio.get_event_loop()
            login_res = await loop.run_in_executor(None, auto.execute_login)
            result["auto_login"] = login_res
        else:
            result["auto_login"] = prereq

    return result


@app.post("/api/broker/breeze/auto-login")
async def trigger_breeze_auto_login():
    """
    Triggers the 100% Zero-Touch TOTP Playwright Auto-Login sequence.
    """
    import asyncio
    from trading_engine.adapters.breeze_autologin import BreezeAutoLogin

    auto = BreezeAutoLogin()
    prereq = auto.check_prerequisites()
    if not prereq["success"]:
        return JSONResponse(status_code=400, content=prereq)

    loop = asyncio.get_event_loop()
    res = await loop.run_in_executor(None, auto.execute_login)
    status_code = 200 if res.get("success") else 500
    return JSONResponse(status_code=status_code, content=res)


@app.api_route("/api/broker/breeze/callback", methods=["GET", "POST"])
async def breeze_oauth_callback(request: Request, apisession: Optional[str] = None):
    """
    Callback endpoint for ICICI Direct Breeze OAuth login redirect.
    Supports both GET query parameters and POST forms/redirects.
    Extracts the apisession token and updates KeyVault.
    """
    token = apisession or request.query_params.get("apisession")
    if not token and request.method == "POST":
        try:
            form = await request.form()
            token = form.get("apisession")
        except Exception:
            pass
        if not token:
            try:
                body = await request.json()
                token = body.get("apisession")
            except Exception:
                pass

    if not token:
        return HTMLResponse(
            "<h3>⚠️ Error: No apisession parameter received from ICICI Direct.</h3>",
            status_code=400
        )

    from trading_engine.core.credentials import SecretKey
    from trading_engine.core.keyvault import get_secret, set_breeze_session_token, set_secret
    set_breeze_session_token(str(token))
    if not get_secret(SecretKey.ACTIVE_BROKER):
        set_secret(SecretKey.ACTIVE_BROKER, "breeze")

    try:
        from trading_engine.adapters.breeze_adapter import default_breeze_adapter
        default_breeze_adapter.reset()
        default_breeze_adapter.connect()
        _sync_daemon_broker_adapters()
        if default_breeze_adapter.is_connected:
            default_breeze_adapter.start_websocket(on_broker_websocket_tick)
    except Exception as e:
        print(f"Server: Error reloading Breeze client on callback: {e}", flush=True)

    html = """
    <!DOCTYPE html>
    <html>
    <head>
        <title>Breeze Authentication Success</title>
        <meta http-equiv="refresh" content="3; url=/" />
        <style>
            body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: #0f172a; color: #f8fafc; display: flex; align-items: center; justify-content: center; height: 100vh; margin: 0; }
            .card { background: #1e293b; padding: 2rem 3rem; border-radius: 12px; border: 1px solid #334155; text-align: center; box-shadow: 0 10px 25px rgba(0,0,0,0.5); }
            h2 { color: #10b981; margin-bottom: 0.5rem; }
            p { color: #94a3b8; font-size: 0.95rem; }
            .btn { display: inline-block; margin-top: 1rem; padding: 0.6rem 1.2rem; background: #3b82f6; color: white; text-decoration: none; border-radius: 6px; font-weight: 500; }
        </style>
    </head>
    <body>
        <div class="card">
            <h2>✅ Breeze Authenticated Successfully!</h2>
            <p>Your ICICI Direct session token has been encrypted into KeyVault.</p>
            <p>Redirecting to dashboard in 3 seconds...</p>
            <a href="/" class="btn">Return to Dashboard</a>
        </div>
    </body>
    </html>
    """
    return HTMLResponse(content=html)


@app.get("/api/broker/kite/login")
async def kite_login_redirect():
    """Redirects user to official Zerodha Kite Connect login page."""
    from trading_engine.core.keyvault import get_kite_credentials
    creds = get_kite_credentials()
    if not creds.api_key:
        return HTMLResponse("<h3>⚠️ Error: Kite API Key is not configured in KeyVault.</h3>", status_code=400)
    login_url = f"https://kite.zerodha.com/connect/login?v=3&api_key={creds.api_key}"
    return RedirectResponse(url=login_url)


@app.api_route("/api/broker/kite/callback", methods=["GET", "POST"])
async def kite_oauth_callback(request: Request, request_token: Optional[str] = None):
    """
    OAuth callback endpoint for Zerodha Kite Connect login.
    Exchanges request_token for daily access_token, encrypts it into KeyVault,
    switches active broker to 'kite', and immediately initiates the Kite live WebSocket stream.
    """
    token = request_token or request.query_params.get("request_token")
    if not token:
        try:
            body = await request.json()
            token = body.get("request_token")
        except Exception:
            pass

    if not token:
        return HTMLResponse(
            "<h3>⚠️ Error: No request_token parameter received from Zerodha Kite.</h3>",
            status_code=400
        )

    from trading_engine.core.credentials import SecretKey
    from trading_engine.core.keyvault import get_secret, get_kite_credentials, set_kite_credentials, set_secret
    creds = get_kite_credentials()

    if not creds.is_login_configured:
        return HTMLResponse(
            "<h3>⚠️ Error: Kite API Key or Secret missing in KeyVault.</h3>",
            status_code=500
        )

    try:
        from kiteconnect import KiteConnect
        kc = KiteConnect(api_key=creds.api_key)
        session_data = kc.generate_session(str(token).strip(), api_secret=creds.api_secret)
        access_token = session_data["access_token"]
        set_kite_credentials(access_token=access_token)
        if not get_secret(SecretKey.ACTIVE_BROKER):
            set_secret(SecretKey.ACTIVE_BROKER, "kite")

        # Hot-reload Kite client and WebSocket
        _cdm.reset_kite()
        _cdm._get_kite()
        from trading_engine.adapters.kite_adapter import default_kite_adapter
        default_kite_adapter.reset()
        default_kite_adapter.connect()
        _sync_daemon_broker_adapters()
        if default_kite_adapter.is_connected:
            default_kite_adapter.start_websocket(on_broker_websocket_tick)
    except Exception as e:
        return HTMLResponse(f"<h3>❌ Failed to generate Kite session: {e}</h3>", status_code=500)

    html = """
    <!DOCTYPE html>
    <html>
    <head>
        <title>Kite Authentication Success</title>
        <meta http-equiv="refresh" content="3; url=/" />
        <style>
            body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: #0f172a; color: #f8fafc; display: flex; align-items: center; justify-content: center; height: 100vh; margin: 0; }
            .card { background: #1e293b; padding: 2rem 3rem; border-radius: 12px; border: 1px solid #334155; text-align: center; box-shadow: 0 10px 25px rgba(0,0,0,0.5); }
            h2 { color: #10b981; margin-bottom: 0.5rem; }
            p { color: #94a3b8; font-size: 0.95rem; }
            .btn { display: inline-block; margin-top: 1rem; padding: 0.6rem 1.2rem; background: #3b82f6; color: white; text-decoration: none; border-radius: 6px; font-weight: 500; }
        </style>
    </head>
    <body>
        <div class="card">
            <h2>✅ Zerodha Kite Authenticated Successfully!</h2>
            <p>Your daily access token has been generated and encrypted into KeyVault.</p>
            <p>Live WebSocket market stream is now active.</p>
            <p>Redirecting to dashboard in 3 seconds...</p>
            <a href="/" class="btn">Return to Dashboard</a>
        </div>
    </body>
    </html>
    """
    return HTMLResponse(content=html)


@app.get("/api/vault/hybrid-routing")
async def get_hybrid_routing_endpoint():
    """Returns per-asset feed routing (INDEX, MCX, GOLD), per-segment live trading accounts, and lock state."""
    from trading_engine.adapters.broker_router import get_routing_config, can_switch_trading_broker, get_trading_locks
    can_switch, reason, active_list = can_switch_trading_broker(
        live_daemon=live_trade_daemon,
        paper_daemon=paper_daemon,
    )
    return {
        "status": "ok",
        "routing": get_routing_config(),
        "trading_lock": {
            "can_switch": can_switch,
            "reason": reason,
            "active_trades": active_list,
        },
        "trading_locks": get_trading_locks(
            live_daemon=live_trade_daemon,
            paper_daemon=paper_daemon,
        ),
    }


@app.post("/api/vault/hybrid-routing")
async def update_hybrid_routing_endpoint(payload: Dict[str, Any] = Body(...)):
    """
    Updates per-asset feed routing (INDEX, MCX, GOLD) and/or runtime live trading account.
    Rejects changing Live Trading Account with HTTP 409 whenever any live trade is active.
    """
    from trading_engine.adapters.broker_router import update_routing_config
    ok, code, body = update_routing_config(
        payload=payload,
        live_daemon=live_trade_daemon,
        paper_daemon=paper_daemon,
    )
    if ok:
        _sync_daemon_broker_adapters()
        try:
            _cdm._option_chain_cache.clear()
        except Exception:
            pass
    return JSONResponse(status_code=code, content=body)


@app.post("/api/vault/trading-broker")
async def set_trading_broker_endpoint(payload: Dict[str, Any] = Body(...)):
    """
    Switches runtime live order execution account ('kite' or 'breeze') ONLY when no live trade is active.
    """
    broker = str(payload.get("broker", payload.get("trading_broker", ""))).strip().lower()
    from trading_engine.adapters.broker_router import update_routing_config
    ok, code, body = update_routing_config(
        payload={"trading_broker": broker},
        live_daemon=live_trade_daemon,
        paper_daemon=paper_daemon,
    )
    if ok:
        _sync_daemon_broker_adapters()
    return JSONResponse(status_code=code, content=body)


@app.post("/api/vault/active-broker")
async def set_active_broker_endpoint(payload: Dict[str, Any] = Body(...)):
    """
    Legacy global broker switcher preserved for backward compatibility;
    keeps both broker WebSockets running in hybrid mode and guards against active live trades.
    """
    broker = str(payload.get("broker", "kite")).strip().lower()
    if broker not in ["kite", "breeze"]:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Broker must be 'kite' or 'breeze'."})

    from trading_engine.adapters.broker_router import update_routing_config
    ok, code, body = update_routing_config(
        payload={"trading_broker": broker},
        live_daemon=live_trade_daemon,
        paper_daemon=paper_daemon,
    )
    if not ok:
        return JSONResponse(status_code=code, content=body)

    from trading_engine.core.keyvault import set_secret
    set_secret("ACTIVE_BROKER", broker)
    _sync_daemon_broker_adapters()

    return {
        "status": "success",
        "active_broker": broker,
        "routing": body.get("routing"),
        "message": f"Active broker switched to {'ICICI Direct Breeze' if broker == 'breeze' else 'Zerodha Kite'}."
    }




# ── Persistent TimescaleDB Tick Writer Buffer (Thread-Safe & Batch-Flushed) ─
_tick_db_buffer: deque = deque(maxlen=50000)
_tick_db_lock: threading.Lock = threading.Lock()
_dropped_tick_counts: Dict[str, int] = {}
_dropped_tick_last_log_min: str = ""
_shadow_tick_last_log_min: str = ""
_shadow_tick_counts: int = 0
_last_clean_nifty_spot_px: float = 0.0
_last_clean_nifty_fut_basis: float = 0.0


def _parse_tick_ts_ist(ts: Optional[Any]) -> datetime:
    from trading_engine.core.trading_calendar import to_ist
    if ts is None:
        return to_ist(None)
    if isinstance(ts, datetime):
        return to_ist(ts)
    if isinstance(ts, (int, float)):
        return to_ist(datetime.fromtimestamp(float(ts)))
    try:
        return to_ist(datetime.fromisoformat(str(ts).replace("Z", "+00:00")))
    except Exception:
        return to_ist(None)


def _should_drop_nifty_tick(symbol: str, px: float, ts: Optional[Any]) -> Optional[str]:
    """
    Ingestion guard for NIFTY / NIFTY 50 spot ticks.
    Returns drop reason string if tick should be dropped, else None.
    """
    global _dropped_tick_last_log_min, _shadow_tick_last_log_min, _shadow_tick_counts, _last_clean_nifty_spot_px, _last_clean_nifty_fut_basis
    sym_u = str(symbol or "").strip().upper()
    if sym_u not in ("NIFTY", "NIFTY 50"):
        return None

    from trading_engine.core.trading_calendar import is_market_open as _cal_is_market_open
    ts_ist = _parse_tick_ts_ist(ts)
    reason = None
    if ts_ist.year < 2020:
        reason = "pre_2020_ts"
    elif not _cal_is_market_open(ts_ist, segment="NSE Cash"):
        reason = "market_closed"
    elif abs(px - 23053.1) < 1e-4:
        reason = "placeholder_23053.1"
    else:
        try:
            fut_px = float(get_live_ltp("NIFTY-I") or 0.0)
        except Exception as e:
            fut_px = 0.0
        if fut_px > 0.0:
            cur_basis = abs(fut_px - px)
            if cur_basis <= 0.05 and _last_clean_nifty_fut_basis > 20.0:
                # Shadow mode: log only, do NOT drop, and do NOT update clean spot/basis state
                _shadow_tick_counts += 1
                cur_min_sh = ts_ist.strftime("%Y-%m-%d %H:%M")
                if cur_min_sh != _shadow_tick_last_log_min:
                    print(
                        f"👻 [TickGuardShadow] would drop ({cur_min_sh}, count={_shadow_tick_counts}): "
                        f"symbol={symbol} price={px:.2f} nifty_i={fut_px:.2f} basis={cur_basis:.2f} "
                        f"last_clean_basis={_last_clean_nifty_fut_basis:.2f}",
                        flush=True,
                    )
                    _shadow_tick_counts = 0
                    _shadow_tick_last_log_min = cur_min_sh
                return None
            if cur_basis > 20.0:
                _last_clean_nifty_fut_basis = cur_basis

    if reason:
        cur_min = ts_ist.strftime("%Y-%m-%d %H:%M")
        _dropped_tick_counts[reason] = _dropped_tick_counts.get(reason, 0) + 1
        if cur_min != _dropped_tick_last_log_min:
            summary = ", ".join(f"{k}={v}" for k, v in sorted(_dropped_tick_counts.items()))
            print(f"🛡️ [TickIngestionGuard] Dropped NIFTY ticks ({cur_min}): {summary}", flush=True)
            _dropped_tick_counts.clear()
            _dropped_tick_last_log_min = cur_min
        return reason

    _last_clean_nifty_spot_px = px
    return None


_depth_db_buffer: deque = deque(maxlen=50000)
_depth_db_lock = threading.Lock()


_IST_TZ = None


def _parse_exchange_ts(raw_ts: Any) -> Optional[datetime]:
    """Best-effort parse of Breeze/Kite exchange timestamp strings into IST-aware datetime."""
    if raw_ts is None or raw_ts == "":
        return None
    if isinstance(raw_ts, datetime):
        return raw_ts
    s = str(raw_ts).strip()
    if not s:
        return None
    global _IST_TZ
    if _IST_TZ is None:
        from datetime import timezone as _tz, timedelta as _td
        _IST_TZ = _tz(_td(hours=5, minutes=30))
    ist_tz = _IST_TZ
    for fmt in ("%a %b %d %H:%M:%S %Y", "%a %b  %d %H:%M:%S %Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.strptime(s, fmt)
            return dt.replace(tzinfo=ist_tz)
        except Exception:
            continue
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ist_tz)
        return dt
    except Exception:
        return None


def enqueue_depth_for_db(
    symbol: str,
    bids: list,
    asks: list,
    total_buy_qty: int = 0,
    total_sell_qty: int = 0,
    ltp: float = 0.0,
    exchange_ts: Any = None,
    source_broker: str = "breeze",
    ts: Optional[datetime] = None,
):
    """Enqueues a Best-5 market depth snapshot for non-blocking bulk persistence into market_depth."""
    try:
        if symbol and (bids or asks):
            ext = _parse_exchange_ts(exchange_ts)
            row = (
                ts or datetime.now(),
                ext,
                str(symbol),
                str(source_broker or "breeze"),
                float(ltp) if ltp and float(ltp) > 0 else None,
                int(total_buy_qty or 0) if total_buy_qty else None,
                int(total_sell_qty or 0) if total_sell_qty else None,
                json.dumps(bids or []),
                json.dumps(asks or []),
            )
            with _depth_db_lock:
                _depth_db_buffer.append(row)
    except Exception as e:
        print(f"⚠️ enqueue_depth_for_db error ({symbol}): {e}", flush=True)


def _flush_depth_batch_sync(db_engine, items: List[tuple]) -> int:
    """Flushes a batch of Best-5 market_depth rows using psycopg2 execute_values."""
    if not items or not db_engine:
        return 0
    with db_engine.begin() as conn:
        driver = str(getattr(getattr(db_engine, "dialect", None), "driver", "") or "").lower()
        if "psycopg2" in driver:
            from psycopg2.extras import execute_values
            raw_conn = conn.connection
            with raw_conn.cursor() as cur:
                execute_values(
                    cur,
                    """
                    INSERT INTO market_depth
                        (timestamp, exchange_ts, symbol, source_broker, ltp, total_buy_qty, total_sell_qty, bids, asks)
                    VALUES %s
                    """,
                    items,
                    template="(%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb)",
                    page_size=1000,
                )
            return len(items)
        return 0


async def run_depth_db_writer():
    """High-throughput background worker that drains _depth_db_buffer into market_depth every 250ms."""
    print("DepthDbWriter: Started high-throughput bulk TimescaleDB writer worker.", flush=True)
    while True:
        try:
            to_write: List[tuple] = []
            with _depth_db_lock:
                while _depth_db_buffer and len(to_write) < 1000:
                    to_write.append(_depth_db_buffer.popleft())
            if to_write and hasattr(state, "db_engine") and state.db_engine:
                try:
                    await asyncio.to_thread(_flush_depth_batch_sync, state.db_engine, to_write)
                except Exception as err:
                    print(f"DepthDbWriter: Flush error: {err}", flush=True)
            with _depth_db_lock:
                has_more = len(_depth_db_buffer) >= 200
            if not has_more:
                await asyncio.sleep(0.25)
        except Exception as e:
            print(f"DepthDbWriter error: {e}", flush=True)
            await asyncio.sleep(0.5)


def enqueue_tick_for_db(
    symbol: str,
    price: float,
    volume: int = 0,
    oi: int = 0,
    ts: Optional[datetime] = None,
    bid_price: Optional[float] = None,
    ask_price: Optional[float] = None,
    bid_qty: int = 0,
    ask_qty: int = 0,
    ltq: Optional[int] = None,
    atp: Optional[float] = None,
    prev_oi: Optional[int] = None,
    turnover: Optional[float] = None,
    total_buy_qty: Optional[int] = None,
    total_sell_qty: Optional[int] = None,
    exchange_ts: Any = None,
):
    """Enqueues tick for thread-safe non-blocking bulk persistence into TimescaleDB tick_data table."""
    try:
        px = float(price or 0.0)
        if px > 0 and symbol:
            if _should_drop_nifty_tick(symbol, px, ts) is not None:
                return
            bp = float(bid_price) if (bid_price is not None and float(bid_price) > 0) else px
            ap = float(ask_price) if (ask_price is not None and float(ask_price) > 0) else px
            ext = _parse_exchange_ts(exchange_ts)
            row = (
                ts or datetime.now(),
                str(symbol),
                px,
                int(volume or 0),
                bp,
                ap,
                int(bid_qty or 0),
                int(ask_qty or 0),
                int(oi or 0),
                float(atp) if (atp is not None and float(atp) > 0) else None,
                int(prev_oi) if (prev_oi is not None and int(prev_oi) > 0) else None,
                float(turnover) if (turnover is not None and float(turnover) > 0) else None,
                int(ltq) if (ltq is not None and int(ltq) > 0) else None,
                int(total_buy_qty) if (total_buy_qty is not None and int(total_buy_qty) > 0) else None,
                int(total_sell_qty) if (total_sell_qty is not None and int(total_sell_qty) > 0) else None,
                ext,
            )
            with _tick_db_lock:
                _tick_db_buffer.append(row)
    except Exception as e:
        print(f"⚠️ enqueue_tick_for_db error ({symbol}): {e}", flush=True)


def _flush_tick_batch_sync(db_engine, items: List[tuple]) -> int:
    """
    Flushes a batch of tick rows in a single multi-row DB roundtrip via psycopg2
    `execute_values` (falling back cleanly to SQLAlchemy executemany for SQLite tests).
    """
    if not items or not db_engine:
        return 0
    rows = items
    with db_engine.begin() as conn:
        driver = str(getattr(getattr(db_engine, "dialect", None), "driver", "") or "").lower()
        if "psycopg2" in driver:
            from psycopg2.extras import execute_values
            raw_conn = conn.connection
            with raw_conn.cursor() as cur:
                execute_values(
                    cur,
                    """
                    INSERT INTO tick_data
                        (timestamp, symbol, price, volume, bid_price, ask_price, bid_qty, ask_qty, oi,
                         atp, prev_oi, turnover, ltq, total_buy_qty, total_sell_qty, exchange_ts)
                    VALUES %s
                    """,
                    rows,
                    page_size=2000,
                )
            return len(rows)

        stmt = text("""
            INSERT INTO tick_data
                (timestamp, symbol, price, volume, bid_price, ask_price, bid_qty, ask_qty, oi,
                 atp, prev_oi, turnover, ltq, total_buy_qty, total_sell_qty, exchange_ts)
            VALUES (:ts, :sym, :p, :v, :bp, :ap, :bq, :aq, :oi,
                    :atp, :prev_oi, :turnover, :ltq, :tbq, :tsq, :ext);
        """)
        conn.execute(
            stmt,
            [
                {
                    "ts": r[0], "sym": r[1], "p": r[2], "v": r[3],
                    "bp": r[4], "ap": r[5], "bq": r[6], "aq": r[7], "oi": r[8],
                    "atp": r[9], "prev_oi": r[10], "turnover": r[11],
                    "ltq": r[12], "tbq": r[13], "tsq": r[14], "ext": r[15],
                }
                for r in rows
            ],
        )
        return len(rows)


async def run_tick_db_writer():
    """
    High-throughput background worker that drains the thread-safe tick buffer
    every 250ms (up to 2,000 rows per single multi-row SQL insert) so TimescaleDB
    stays <1s behind real time even during heavy multi-broker WebSocket bursts.
    """
    print("TickDbWriter: Started high-throughput bulk TimescaleDB writer worker.", flush=True)

    while True:
        try:
            to_write: List[tuple] = []
            with _tick_db_lock:
                while _tick_db_buffer and len(to_write) < 2000:
                    to_write.append(_tick_db_buffer.popleft())

            if to_write and hasattr(state, "db_engine") and state.db_engine:
                try:
                    await asyncio.to_thread(_flush_tick_batch_sync, state.db_engine, to_write)
                except Exception as err:
                    print(f"TickDbWriter: Flush error: {err}", flush=True)

            # Drain immediately if a backlog remains; otherwise sleep 250ms
            with _tick_db_lock:
                has_more = len(_tick_db_buffer) >= 200
            if not has_more:
                await asyncio.sleep(0.25)
        except Exception as e:
            print(f"TickDbWriter error: {e}", flush=True)
            await asyncio.sleep(0.5)


_server_event_loop: Optional[asyncio.AbstractEventLoop] = None


async def _broadcast_contract_packet(symbol: str, clients: List, packet: Dict[str, Any]):
    if not clients:
        return

    async def _send(ws):
        try:
            await asyncio.wait_for(ws.send_json(packet), timeout=0.20)
            return None
        except Exception:
            return ws

    results = await asyncio.gather(*[_send(ws) for ws in clients], return_exceptions=True)
    dead = [res for res in results if res and not isinstance(res, Exception)]
    for ws in dead:
        unregister_contract_client(symbol, ws)


_last_broker_symbol_tick_time: dict = {}

_accepted_tick_counts: Dict[tuple, int] = {}
_accepted_tick_last_log_min: str = ""
_cross_broker_last_log_min: Dict[tuple, str] = {}
_last_ws_nifty_px: float = 0.0
_last_wd_nifty_px: float = 0.0
_wd_max_drift_in_min: float = 0.0


def on_broker_websocket_tick(tick: Dict[str, Any]):
    """
    Sub-second broker WebSocket callback.
    Called directly whenever a live tick arrives from Kite or Breeze socket:
    0. Drops duplicate cross-broker ticks when symbol is assigned to the other provider
    1. Updates in-memory price bus
    2. Updates decoupled background contract engine, PaperTradeDaemon & LiveTradeDaemon
    3. Queues tick for batch DB insert
    4. Dispatches tick to UI clients with ZERO latency
    """
    global _accepted_tick_last_log_min
    try:
        symbol = tick.get("symbol")
        if not symbol:
            return
        # Route pure .2 Market Depth packets directly to market_depth table (never touch LTP/candle/daemon buses)
        if tick.get("packet_type") == "depth":
            try:
                if "live_trade_daemon" in globals() and hasattr(live_trade_daemon, "update_depth"):
                    live_trade_daemon.update_depth(tick)
            except Exception:
                pass
            enqueue_depth_for_db(
                symbol=symbol,
                bids=tick.get("bids") or [],
                asks=tick.get("asks") or [],
                total_buy_qty=int(tick.get("total_buy_qty") or 0),
                total_sell_qty=int(tick.get("total_sell_qty") or 0),
                ltp=float(tick.get("ltp") or 0.0),
                exchange_ts=tick.get("exchange_ts"),
                source_broker=str(tick.get("source_broker") or "breeze"),
            )
            return
        if symbol in ("BSE SENSEX", "BSESEN", "BSE:SENSEX"):
            symbol = "SENSEX"

        src_broker = str(tick.get("source_broker") or "").strip().lower()
        if src_broker in ("kite", "breeze"):
            _last_broker_symbol_tick_time[(src_broker, symbol)] = time.time()
            try:
                from trading_engine.adapters.broker_router import get_feed_broker_for_symbol
                expected_broker = get_feed_broker_for_symbol(symbol)
                if expected_broker and src_broker != expected_broker:
                    # If expected broker has received a tick for this symbol in last 2.5s, prioritize it.
                    # Otherwise, seamlessly fall back to connected broker tick so candle formation is never starved.
                    last_exp_tick = _last_broker_symbol_tick_time.get((expected_broker, symbol), 0.0)
                    if (time.time() - last_exp_tick) < 2.5:
                        return
                    cur_min_cb = datetime.now().strftime("%Y-%m-%d %H:%M")
                    cb_key = (symbol, src_broker)
                    if _cross_broker_last_log_min.get(cb_key) != cur_min_cb:
                        _cross_broker_last_log_min[cb_key] = cur_min_cb
                        print(f"🔀 [CrossBrokerFallback] Accepted non-owner tick: symbol={symbol} src={src_broker} owner={expected_broker} (owner silent >=2.5s)", flush=True)
            except Exception as cb_err:
                print(f"⚠️ CrossBrokerFallback check error ({symbol}): {cb_err}", flush=True)

        ltp = float(tick.get("price") or tick.get("last") or 0.0)
        if ltp <= 0:
            return
        ts = tick.get("timestamp") or tick.get("datetime") or datetime.now().isoformat()

        if _should_drop_nifty_tick(symbol, ltp, ts) is not None:
            return

        if symbol in ("NIFTY", "NIFTY 50", "NIFTY-I"):
            global _last_ws_nifty_px, _last_wd_nifty_px, _wd_max_drift_in_min
            if symbol in ("NIFTY", "NIFTY 50"):
                if src_broker in ("kite", "breeze"):
                    _last_ws_nifty_px = ltp
                elif src_broker == "rest_watchdog":
                    _last_wd_nifty_px = ltp
                if _last_ws_nifty_px > 0 and _last_wd_nifty_px > 0:
                    _wd_max_drift_in_min = max(_wd_max_drift_in_min, abs(_last_wd_nifty_px - _last_ws_nifty_px))
            cur_min_acc = _parse_tick_ts_ist(ts).strftime("%Y-%m-%d %H:%M")
            acc_key = (symbol, src_broker or "unknown")
            _accepted_tick_counts[acc_key] = _accepted_tick_counts.get(acc_key, 0) + 1
            if cur_min_acc != _accepted_tick_last_log_min:
                if _accepted_tick_counts:
                    acc_summary = ", ".join(f"{s}:{b}={c}" for (s, b), c in sorted(_accepted_tick_counts.items()))
                    print(f"📊 [TickAccepted] ({cur_min_acc}) {acc_summary} | wd_ws_max_diff={_wd_max_drift_in_min:.2f}", flush=True)
                    _accepted_tick_counts.clear()
                    _wd_max_drift_in_min = 0.0
                _accepted_tick_last_log_min = cur_min_acc

        # Update current spot for active indices
        if symbol in ("NIFTY", "NIFTY 50", "SENSEX", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "BSE:SENSEX", "BSESEN"):
            state.current_spot = ltp
            update_live_index_spot(symbol, ltp)

        # 1. Update in-memory price bus
        push_to_price_bus(symbol, ltp, ts, source=src_broker.upper() if src_broker else "VPS_LIVE_FEED")
        if symbol == "SENSEX":
            push_to_price_bus("BSE:SENSEX", ltp, ts, source=src_broker.upper() if src_broker else "VPS_LIVE_FEED")
            push_to_price_bus("BSESEN", ltp, ts, source=src_broker.upper() if src_broker else "VPS_LIVE_FEED")

        # 2. Decoupled background SL / Target / Limit execution
        # Evaluates open positions and pending orders regardless of current UI screen
        contract_engine.update_price_tick(symbol, ltp)

        # 2b. Autonomous Background Paper Trade Daemon
        try:
            paper_daemon.on_tick(tick)
            if _paper_websockets and _server_event_loop and not _server_event_loop.is_closed():
                paper_packet = {
                    "type": "PAPER_TICK",
                    "symbol": symbol,
                    "ltp": round(ltp, 2),
                    "indices": paper_daemon.get_indices_list() if hasattr(paper_daemon, "get_indices_list") else (list(paper_daemon.indices.values()) if hasattr(paper_daemon, "indices") else []),
                    "active_trade": paper_daemon.active_trade,
                    "buyer_strength": round(paper_daemon.buyer_strength, 1),
                    "seller_strength": round(paper_daemon.seller_strength, 1),
                    "capital": round(paper_daemon.capital, 2),
                    "total_capital": round(paper_daemon.capital, 2),
                    "equity_capital": round(getattr(paper_daemon, "equity_capital", 20000.0), 2),
                    "commodity_capital": round(getattr(paper_daemon, "commodity_capital", 50000.0), 2),
                    "gold_capital": round(getattr(paper_daemon, "gold_capital", 50000.0), 2),
                    "equity_available_capital": round(getattr(paper_daemon, "equity_available_capital", 20000.0), 2),
                    "commodity_available_capital": round(getattr(paper_daemon, "commodity_available_capital", 50000.0), 2),
                    "gold_available_capital": round(getattr(paper_daemon, "gold_available_capital", 50000.0), 2),
                    "gold_trading_enabled": bool(getattr(paper_daemon, "gold_trading_enabled", False)),
                    "blocked_capital": round(getattr(paper_daemon, "blocked_capital", 0.0), 2),
                    "available_capital": round(getattr(paper_daemon, "available_capital", paper_daemon.capital), 2),
                    "timestamp": ts
                }
                asyncio.run_coroutine_threadsafe(_broadcast_paper_tick(paper_packet), _server_event_loop)
        except Exception as ex:
            logger.error(f"PaperDaemon on_tick error: {ex}", exc_info=True)

        # 2c. Autonomous Background Live Trade Daemon
        try:
            live_trade_daemon.on_tick(tick)
            if _live_websockets and _server_event_loop and not _server_event_loop.is_closed():
                rec_active = live_trade_daemon.get_active_recommendation()
                live_packet = {
                    "type": "LIVE_TICK",
                    "symbol": symbol,
                    "ltp": round(ltp, 2),
                    "is_armed": live_trade_daemon.is_armed,
                    "index_live_mode": getattr(live_trade_daemon, "index_live_mode", "Disabled"),
                    "commodity_live_mode": getattr(live_trade_daemon, "commodity_live_mode", "Disabled"),
                    "gold_live_mode": getattr(live_trade_daemon, "gold_live_mode", "Disabled"),
                    "indices": live_trade_daemon.get_indices_list() if hasattr(live_trade_daemon, "get_indices_list") else (list(live_trade_daemon.indices.values()) if hasattr(live_trade_daemon, "indices") else []),
                    "active_trade": live_trade_daemon.active_trade,
                    "recommendations": getattr(live_trade_daemon, "recommendations", {}),
                    "active_recommendation": rec_active,
                    "buyer_strength": round(live_trade_daemon.buyer_strength, 1),
                    "seller_strength": round(live_trade_daemon.seller_strength, 1),
                    "capital": round(live_trade_daemon.capital, 2),
                    "blocked_capital": round(live_trade_daemon.blocked_capital, 2),
                    "available_capital": round(live_trade_daemon.available_capital, 2),
                    "equity_capital": round(getattr(live_trade_daemon, "equity_capital", 0.0), 2),
                    "equity_blocked_capital": round(getattr(live_trade_daemon, "equity_blocked_capital", 0.0), 2),
                    "equity_available_capital": round(getattr(live_trade_daemon, "equity_available_capital", 0.0), 2),
                    "commodity_capital": round(getattr(live_trade_daemon, "commodity_capital", 0.0), 2),
                    "commodity_blocked_capital": round(getattr(live_trade_daemon, "commodity_blocked_capital", 0.0), 2),
                    "commodity_available_capital": round(getattr(live_trade_daemon, "commodity_available_capital", 0.0), 2),
                    "allocated_fno": round(getattr(live_trade_daemon, "allocated_fno", 0.0), 2),
                    "available_fno": round(getattr(live_trade_daemon, "available_fno", 0.0), 2),
                    "blocked_fno": round(getattr(live_trade_daemon, "blocked_fno", 0.0), 2),
                    "allocated_commodity": round(getattr(live_trade_daemon, "allocated_commodity", 0.0), 2),
                    "available_commodity": round(getattr(live_trade_daemon, "available_commodity", 0.0), 2),
                    "blocked_commodity": round(getattr(live_trade_daemon, "blocked_commodity", 0.0), 2),
                    "gold_capital": round(getattr(live_trade_daemon, "gold_capital", 0.0), 2),
                    "gold_available_capital": round(getattr(live_trade_daemon, "gold_available_capital", 0.0), 2),
                    "timestamp": ts
                }
                asyncio.run_coroutine_threadsafe(_broadcast_live_tick(live_packet), _server_event_loop)
        except Exception:
            pass

        # 3. Non-blocking buffer for high-throughput TimescaleDB bulk insert
        enqueue_tick_for_db(
            symbol,
            ltp,
            int(tick.get("volume", 0) or 0),
            int(tick.get("oi", 0) or 0),
            bid_price=tick.get("bid_price"),
            ask_price=tick.get("ask_price"),
            bid_qty=int(tick.get("bid_qty", 0) or 0),
            ask_qty=int(tick.get("ask_qty", 0) or 0),
            ltq=tick.get("ltq"),
            atp=tick.get("atp"),
            prev_oi=tick.get("prev_oi"),
            turnover=tick.get("turnover"),
            total_buy_qty=tick.get("total_buy_qty"),
            total_sell_qty=tick.get("total_sell_qty"),
            exchange_ts=tick.get("exchange_ts"),
        )

        # 4. Zero-latency instant push to UI clients
        clients = get_contract_clients(symbol)
        if clients and _server_event_loop and not _server_event_loop.is_closed():
            fc = update_forming_candle(symbol, ltp)
            packet = {
                "type": "CONTRACT_TICK",
                "symbol": symbol,
                "ltp": round(ltp, 2),
                "forming_candle": fc,
                "timestamp": ts,
                "volume": int(tick.get("volume", 0) or 0),
                "oi": int(tick.get("oi", 0) or 0),
            }
            asyncio.run_coroutine_threadsafe(_broadcast_contract_packet(symbol, clients, packet), _server_event_loop)
    except Exception:
        pass


def get_active_broker_adapter():
    """Returns the adapter singleton for the currently active broker."""
    broker = (get_secret("ACTIVE_BROKER") or "kite").strip().lower()
    if broker == "kite":
        from trading_engine.adapters.kite_adapter import default_kite_adapter
        return default_kite_adapter
    else:
        from trading_engine.adapters.breeze_adapter import default_breeze_adapter
        return default_breeze_adapter


def _sync_daemon_broker_adapters(adapter=None) -> None:
    """Attaches both Kite & Breeze singletons plus primary/execution adapters to paper & live daemons."""
    from trading_engine.adapters.kite_adapter import default_kite_adapter
    from trading_engine.adapters.breeze_adapter import default_breeze_adapter
    from trading_engine.adapters.broker_router import get_trading_adapter

    if adapter is not None:
        paper_daemon.broker_adapter = adapter
        live_trade_daemon.broker_adapter = adapter
        return

    adapters_map = {
        "kite": default_kite_adapter,
        "breeze": default_breeze_adapter,
    }
    paper_daemon.broker_adapters = adapters_map
    live_trade_daemon.broker_adapters = adapters_map
    paper_daemon.broker_adapter = get_active_broker_adapter()
    live_trade_daemon.broker_adapter = get_trading_adapter()


def _collect_daemon_active_contracts() -> set:
    """Collects all active option contract symbols across paper & live daemon multi-segment positions."""
    contracts = set()
    for daemon in (paper_daemon, live_trade_daemon):
        active_map = getattr(daemon, "active_trades", None)
        if isinstance(active_map, dict):
            for pos in active_map.values():
                if isinstance(pos, dict):
                    if pos.get("contract"):
                        contracts.add(pos["contract"])
                    if pos.get("trading_symbol"):
                        contracts.add(pos["trading_symbol"])
        single_pos = getattr(daemon, "active_trade", None)
        if isinstance(single_pos, dict):
            if single_pos.get("contract"):
                contracts.add(single_pos["contract"])
            if single_pos.get("trading_symbol"):
                contracts.add(single_pos["trading_symbol"])
    return contracts


def _partition_symbols_by_feed_broker(symbols: set) -> Dict[str, set]:
    """Partitions desired market symbols across 'kite' and 'breeze' using BrokerRouter, with dynamic fallback to connected broker."""
    from trading_engine.adapters.broker_router import get_feed_broker_for_symbol, classify_symbol_group
    from trading_engine.adapters.kite_adapter import default_kite_adapter
    from trading_engine.adapters.breeze_adapter import default_breeze_adapter

    kite_alive = bool(getattr(default_kite_adapter, "is_connected", False) and (default_kite_adapter.is_ws_alive() if hasattr(default_kite_adapter, "is_ws_alive") else True))
    breeze_alive = bool(getattr(default_breeze_adapter, "is_connected", False) and (default_breeze_adapter.is_ws_alive() if hasattr(default_breeze_adapter, "is_ws_alive") else True))

    by_broker: Dict[str, set] = {"kite": set(), "breeze": set()}
    for sym in symbols:
        if not sym:
            continue
        target = get_feed_broker_for_symbol(sym)
        grp = classify_symbol_group(sym)
        # Smart failover if target broker is not connected/streaming
        # Only failover Index symbols (NIFTY, BANKNIFTY) to Breeze; keep MCX/Gold options targeted to Kite
        if target == "kite" and not kite_alive and breeze_alive:
            if grp not in ("mcx", "gold") or not any(ch.isdigit() for ch in sym):
                target = "breeze"
        elif target == "breeze" and not breeze_alive and kite_alive:
            target = "kite"

        if target not in by_broker:
            target = "breeze" if breeze_alive else "kite"
        by_broker[target].add(sym)
    return by_broker


async def run_active_position_quote_watchdog():
    """
    Guarantees active trade & benchmark prices never freeze even if WebSocket disconnects.
    Polls live quotes via REST every 2-3 seconds for:
    1. Active positions in PaperTradeDaemon & LiveTradeDaemon (e.g. NIFTY26N1725250PE, CRUDEOIL, etc.)
    2. Primary benchmarks (NIFTY, CRUDEOIL, GOLD)
    Injects ticks into on_broker_websocket_tick() so SL/Target/PnL update in real time.
    """
    print("ActivePositionWatchdog: Started live REST quote fallback daemon.", flush=True)
    from trading_engine.adapters.broker_router import get_feed_adapter_for_symbol
    from trading_engine.adapters.breeze_adapter import default_breeze_adapter
    from trading_engine.adapters.kite_adapter import default_kite_adapter

    last_disk_save = 0.0

    while True:
        try:
            now_epoch = time.time()
            symbols_to_poll = set()

            # 1. Collect active contracts and underlyings from Paper Trade Daemon
            if hasattr(paper_daemon, "active_trades") and paper_daemon.active_trades:
                for pos in list(paper_daemon.active_trades.values()):
                    if pos and pos.get("contract"):
                        symbols_to_poll.add(str(pos["contract"]).strip())
                    if pos and pos.get("symbol"):
                        symbols_to_poll.add(str(pos["symbol"]).strip())
            elif getattr(paper_daemon, "active_trade", None):
                pos = paper_daemon.active_trade
                if pos and pos.get("contract"):
                    symbols_to_poll.add(str(pos["contract"]).strip())
                if pos and pos.get("symbol"):
                    symbols_to_poll.add(str(pos["symbol"]).strip())

            # 2. Collect active contracts and underlyings from Live Trade Daemon
            if hasattr(live_trade_daemon, "active_trades") and live_trade_daemon.active_trades:
                for pos in list(live_trade_daemon.active_trades.values()):
                    if pos and pos.get("contract"):
                        symbols_to_poll.add(str(pos["contract"]).strip())
                    if pos and pos.get("trading_symbol"):
                        symbols_to_poll.add(str(pos["trading_symbol"]).strip())
                    if pos and pos.get("symbol"):
                        symbols_to_poll.add(str(pos["symbol"]).strip())
            elif getattr(live_trade_daemon, "active_trade", None):
                pos = live_trade_daemon.active_trade
                if pos and pos.get("contract"):
                    symbols_to_poll.add(str(pos["contract"]).strip())
                if pos and pos.get("trading_symbol"):
                    symbols_to_poll.add(str(pos["trading_symbol"]).strip())
                if pos and pos.get("symbol"):
                    symbols_to_poll.add(str(pos["symbol"]).strip())

            # 2.5 Include pinned trade symbols from registry
            try:
                from trading_engine.web.contract_data_manager import get_pinned_trade_symbols
                for ps in get_pinned_trade_symbols():
                    if ps:
                        symbols_to_poll.add(ps)
            except Exception:
                pass

            # 3. Always include core benchmark underlyings during their respective market sessions
            if is_market_open_now():
                symbols_to_poll.add("NIFTY")
            if hasattr(paper_daemon, "is_market_open") and paper_daemon.is_market_open("MCX Commodity"):
                symbols_to_poll.add("CRUDEOIL")
                symbols_to_poll.add("GOLD")

            # 4. Poll live quote for each symbol if not actively streaming on WebSocket
            for sym in list(symbols_to_poll):
                try:
                    quote = None
                    adapter = get_feed_adapter_for_symbol(sym)
                    if adapter:
                        try:
                            quote = await asyncio.to_thread(adapter.get_quote, sym)
                        except Exception:
                            quote = None
                    if not quote:
                        if default_breeze_adapter.is_configured():
                            try:
                                quote = await asyncio.to_thread(default_breeze_adapter.get_quote, sym)
                            except Exception:
                                quote = None
                        elif default_kite_adapter.is_configured():
                            try:
                                quote = await asyncio.to_thread(default_kite_adapter.get_quote, sym)
                            except Exception:
                                quote = None

                    if quote and quote.get("price") and float(quote["price"]) > 0:
                        ltp = float(quote["price"])
                        tick = {
                            "symbol": sym,
                            "price": ltp,
                            "last": ltp,
                            "open": float(quote.get("open") or ltp),
                            "high": float(quote.get("high") or ltp),
                            "low": float(quote.get("low") or ltp),
                            "close": float(quote.get("close") or ltp),
                            "volume": int(quote.get("volume") or 0),
                            "timestamp": quote.get("timestamp") or datetime.now().isoformat(),
                            "source_broker": "rest_watchdog",
                        }
                        on_broker_websocket_tick(tick)
                except Exception as sym_err:
                    print(f"⚠️ ActivePositionWatchdog quote poll error ({sym}): {sym_err}", flush=True)
                await asyncio.sleep(0.3)

            # Periodic disk persistence of active paper state every 10 seconds
            if now_epoch - last_disk_save >= 10.0:
                try:
                    if hasattr(paper_daemon, "save_state"):
                        paper_daemon.save_state()
                    last_disk_save = now_epoch
                except Exception as save_err:
                    print(f"⚠️ ActivePositionWatchdog save_state error: {save_err}", flush=True)

        except Exception as e:
            print(f"⚠️ ActivePositionWatchdog loop error: {e}", flush=True)

        await asyncio.sleep(2.0)


async def run_broker_websocket_stream():
    """
    Hybrid Dual-Broker WebSocket watchdog with continuous auto-reconnection.
    Maintains authenticated REST + WebSocket sessions for BOTH Zerodha Kite and
    ICICI Direct Breeze simultaneously whenever configured.
    """
    print("BrokerWebSocketStream: Initializing hybrid dual-broker WebSocket watchdog (0 REST polling)...", flush=True)
    from trading_engine.adapters.kite_adapter import default_kite_adapter
    from trading_engine.adapters.breeze_adapter import default_breeze_adapter

    while True:
        try:
            _sync_daemon_broker_adapters()
            for broker_name, adapter in (("kite", default_kite_adapter), ("breeze", default_breeze_adapter)):
                try:
                    if adapter.is_configured():
                        if not adapter.is_connected:
                            await asyncio.to_thread(adapter.connect)
                        ws_alive = adapter.is_ws_alive() if hasattr(adapter, "is_ws_alive") else bool(getattr(adapter, "ws_connected", False))
                        if adapter.is_connected and not ws_alive:
                            connected = await asyncio.to_thread(adapter.start_websocket, on_broker_websocket_tick)
                            if connected:
                                print(f"BrokerWebSocketStream: {broker_name.upper()} WebSocket stream active and connected.", flush=True)
                except Exception as b_err:
                    print(f"BrokerWebSocketStream ({broker_name.upper()}) watchdog error: {b_err}", flush=True)
        except Exception as e:
            print(f"BrokerWebSocketStream: WebSocket stream watchdog error: {e}", flush=True)
        await asyncio.sleep(15.0)


async def run_broker_subscription_manager():
    """
    Continuous per-provider background subscription manager.
    Maintains subscriptions for core benchmarks, rolling ATM ± 5 option strikes across
    Index/MCX/Gold (even when no trade is active), active positions, pending orders,
    and UI contracts — partitioned cleanly across Kite & Breeze via BrokerRouter.
    """
    print("BrokerSubscriptionManager: Started hybrid multi-broker subscription daemon.", flush=True)
    from trading_engine.adapters.kite_adapter import default_kite_adapter
    from trading_engine.adapters.breeze_adapter import default_breeze_adapter

    subscribed_by_broker: Dict[str, set] = {"kite": set(), "breeze": set()}
    failed_retry_until: Dict[tuple, float] = {}
    prev_ws_alive: Dict[str, bool] = {"kite": False, "breeze": False}
    core_index_symbols = {"NIFTY", "SENSEX", "NIFTY-I", "CRUDEOIL", "NATURALGAS", "GOLD"}

    while True:
        try:
            now_epoch = time.time()
            engine_syms = set(contract_engine.get_monitored_symbols())
            ui_syms = set(get_all_subscribed_symbols())
            daemon_syms = _collect_daemon_active_contracts()
            self_engine_syms = {c for cs in list(_self_engine_feed_clients.values()) for c in cs if c}
            # Prioritize NIFTY (BANKNIFTY stopped per user request to reserve Breeze WebSocket slots for full NIFTY coverage)
            rolling_atm_syms = set(_cdm.get_rolling_option_watch_symbols(
                underlyings=["NIFTY", "SENSEX", "CRUDEOIL", "NATURALGAS", "GOLD"],
                strike_radius=5,
            ))
            desired_symbols = engine_syms | ui_syms | core_index_symbols | daemon_syms | self_engine_syms | rolling_atm_syms

            desired_by_broker = _partition_symbols_by_feed_broker(desired_symbols)

            # High-priority redundancy: actively stream running trade + UI-viewed contracts across BOTH connected brokers
            for active_sym in (daemon_syms | self_engine_syms | ui_syms | set(_cdm.get_pinned_trade_symbols())):
                if active_sym:
                    desired_by_broker.setdefault("kite", set()).add(active_sym)
                    desired_by_broker.setdefault("breeze", set()).add(active_sym)
            # Always subscribe NIFTY-I on Breeze WebSocket (0 REST calls) so futures basis/OI/Best-5 depth are recorded
            desired_by_broker.setdefault("breeze", set()).add("NIFTY-I")

            for broker_name, adapter in (("kite", default_kite_adapter), ("breeze", default_breeze_adapter)):
                ws_alive = adapter.is_ws_alive() if hasattr(adapter, "is_ws_alive") else bool(getattr(adapter, "ws_connected", False))
                if not (getattr(adapter, "is_connected", False) and ws_alive):
                    if prev_ws_alive.get(broker_name):
                        subscribed_by_broker[broker_name].clear()
                    prev_ws_alive[broker_name] = False
                    continue

                if not prev_ws_alive.get(broker_name):
                    subscribed_by_broker[broker_name].clear()
                prev_ws_alive[broker_name] = True

                want = desired_by_broker.get(broker_name, set())
                have = subscribed_by_broker[broker_name]

                to_sub = sorted(
                    want - have,
                    key=lambda s: (0 if s in ("NIFTY", "NIFTY-I") else (1 if s.startswith("NIFTY ") else 2), s),
                )
                for sym in to_sub:
                    retry_key = (broker_name, sym)
                    if failed_retry_until.get(retry_key, 0.0) > now_epoch:
                        continue
                    success = await asyncio.to_thread(adapter.subscribe_feeds, sym)
                    if success:
                        have.add(sym)
                        failed_retry_until.pop(retry_key, None)
                    else:
                        failed_retry_until[retry_key] = now_epoch + 300.0

                to_unsub = have - want
                for sym in to_unsub:
                    await asyncio.to_thread(adapter.unsubscribe_feeds, sym)
                    have.discard(sym)
        except Exception:
            pass
        await asyncio.sleep(5.0)



async def run_contract_tick_broadcaster():
    """
    Dedicated high-frequency tick broadcaster for /contract WebSocket clients.
    Watches in-memory bus and /tmp/td_live_prices.json every 50ms.
    Pushes CONTRACT_TICK immediately when price changes.
    """
    print("ContractTickBroadcaster: Started zero-latency loop (50ms).", flush=True)
    last_sent_prices: Dict[str, float] = {}

    while True:
        try:
            symbols = get_all_subscribed_symbols()
            if symbols:
                cache = get_all_live_prices()
                now_iso = datetime.now().isoformat()
                for symbol in symbols:
                    entry = cache.get(symbol) or cache.get(symbol.upper())
                    if not entry or not entry.get("price"):
                        continue
                    ltp = float(entry["price"])
                    prev = last_sent_prices.get(symbol)
                    if prev is not None and abs(prev - ltp) < 1e-4:
                        continue
                    last_sent_prices[symbol] = ltp
                    contract_engine.update_price_tick(symbol, ltp)

                    fc = update_forming_candle(symbol, ltp)
                    clients = get_contract_clients(symbol)
                    if not clients:
                        continue
                    packet = {
                        "type": "CONTRACT_TICK",
                        "symbol": symbol,
                        "ltp": round(ltp, 2),
                        "forming_candle": fc,
                        "timestamp": now_iso,
                    }
                    dead = []
                    for ws in clients:
                        try:
                            await asyncio.wait_for(ws.send_json(packet), timeout=0.1)
                        except Exception:
                            dead.append(ws)
                    for ws in dead:
                        unregister_contract_client(symbol, ws)
        except Exception:
            pass
        await asyncio.sleep(0.05)  # 50ms loop = 20 checks/second


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("trading_engine.web.server:app", host="0.0.0.0", port=8080)



