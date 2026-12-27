"""
FastAPI Router for 3-Layer Quant Architecture:
───────────────────────────────────────────────
Exposes endpoints for Quant Core, Backtest Engine (Layer B), and Live Engine (Layer C).
Provides real backtest execution, performance reporting, and execution log persistence.
"""
from fastapi import APIRouter, HTTPException, Body, Query
from typing import Dict, Any, List, Optional
from pathlib import Path
import json
import asyncio
from datetime import datetime

from trading_engine.live_engine.engine import LiveEngine, format_trading_date_with_expiry

quant_router = APIRouter(prefix="/api/quant", tags=["quant-engine"])

REPORTS_DIR = Path(__file__).resolve().parent.parent.parent / "reports"
LOGS_FILE = REPORTS_DIR / "backtest_execution_logs.json"


def _load_persisted_logs() -> List[Dict[str, Any]]:
    """Loads saved backtest execution logs from disk."""
    if LOGS_FILE.exists():
        try:
            return json.loads(LOGS_FILE.read_text(encoding="utf-8"))
        except Exception:
            return []
    return []


def _save_persisted_logs(logs: List[Dict[str, Any]]):
    """Saves backtest execution logs to disk."""
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_FILE.write_text(json.dumps(logs[:100], indent=2), encoding="utf-8")


from trading_engine.backtest_engine.engine import BacktestEngine

_backtest_engine = BacktestEngine()


@quant_router.post("/backtest/run")
async def run_quant_backtest(payload: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
    """
    Executes standard quantitative backtest via Layer B Backtest Engine.
    Shared identically with Quant Studio VS Code Extension.
    """
    # Normalize input parameter keys
    date_from = payload.get("dateFrom") or payload.get("startDate") or "2026-10-29"
    date_to = payload.get("dateTo") or payload.get("endDate") or "2026-10-30"
    option_type = payload.get("optionType") or "ATM"
    capital = float(payload.get("capital") or 50000.0)

    raw_symbols = payload.get("symbols")
    if not raw_symbols:
        raw_symbols = payload.get("symbol") or "NIFTY50"
    if isinstance(raw_symbols, str):
        symbols = [s.strip().upper() for s in raw_symbols.split(",") if s.strip()]
    elif isinstance(raw_symbols, list):
        symbols = [str(s).strip().upper() for s in raw_symbols if str(s).strip()]
    else:
        symbols = ["NIFTY50"]

    raw_segments = payload.get("segments")
    if not raw_segments:
        raw_segments = payload.get("segment") or "NSE"
    if isinstance(raw_segments, str):
        segments = [s.strip().upper() for s in raw_segments.split(",") if s.strip()]
    elif isinstance(raw_segments, list):
        segments = [str(s).strip().upper() for s in raw_segments if str(s).strip()]
    else:
        segments = ["NSE"]
    
    strat = payload.get("strategy") or payload.get("indicator")
    if not strat and isinstance(payload.get("strategies"), list) and payload.get("strategies"):
        strat = payload["strategies"][0]
    elif not strat and isinstance(payload.get("indicators"), list) and payload.get("indicators"):
        strat = payload["indicators"][0]
    strategy = strat or "Adaptive Trend Pro"
    strat_lower = strategy.lower()
    default_sizing = (
        "cap_95pct" if ("lt65" in strat_lower or "lintree" in strat_lower)
        else ("cap_50pct" if ("optvix" in strat_lower or "opt_vix" in strat_lower)
              else ("compounding_7pct" if ("xgboost" in strat_lower or "ai_trader" in strat_lower or "78l" in strat_lower or "macro" in strat_lower or "auto" in strat_lower) else "conservative"))
    )

    raw_max_trades = payload.get("maxTradesPerDay")
    if raw_max_trades is None:
        raw_max_trades = payload.get("max_trades_per_day")
    if raw_max_trades is None:
        raw_max_trades = 4

    params = {
        "symbols": symbols,
        "symbol": symbols[0] if len(symbols) == 1 else ("ALL" if "ALL" in symbols else ", ".join(symbols)),
        "segments": segments,
        "segment": segments[0] if len(segments) == 1 else ("ALL" if "ALL" in segments else ", ".join(segments)),
        "dateFrom": date_from,
        "dateTo": date_to,
        "optionType": option_type,
        "capital": capital,
        "strategy": strategy,
        "maxTradesPerDay": raw_max_trades,
        "blockedTimeSlots": payload.get("blockedTimeSlots") or payload.get("blocked_time_slots") or [],
        "sizingMode": payload.get("sizingMode") or payload.get("sizing_mode") or default_sizing,
        "recomputeSignals": bool(payload.get("recomputeSignals") or payload.get("recompute_signals")),
    }

    try:
        engine = BacktestEngine()
        loop = asyncio.get_running_loop()
        results = await loop.run_in_executor(None, engine.run_backtest, params)

        # Attach days-remaining-to-expiry per trade date for NIFTY (N), SENSEX (S), CRUDE (C)
        try:
            import os, psycopg2
            from dotenv import load_dotenv
            from trading_engine.quant_core.option_pricing import (
                resolve_nse_equity_expiry,
                resolve_mcx_crude_expiry,
            )
            load_dotenv(".env")
            db_expiries = {"NIFTY": [], "SENSEX": [], "CRUDEOIL": []}
            if os.getenv("DATABASE_URL"):
                try:
                    con = psycopg2.connect(os.environ["DATABASE_URL"])
                    cur = con.cursor()
                    for und in ("NIFTY", "SENSEX", "CRUDEOIL"):
                        cur.execute(
                            "SELECT DISTINCT expiry FROM option_chain WHERE underlying=%s AND expiry IS NOT NULL ORDER BY expiry",
                            (und,),
                        )
                        db_expiries[und] = [r[0] for r in cur.fetchall()]
                    con.close()
                except Exception:
                    pass

            def _next_dte(und: str, d_date, d_dt):
                for exp_d in db_expiries.get(und, []):
                    if exp_d >= d_date:
                        return (exp_d - d_date).days
                if und == "CRUDEOIL":
                    return max(0, (resolve_mcx_crude_expiry(d_dt) - d_date).days)
                return max(0, (resolve_nse_equity_expiry(und, d_dt) - d_date).days)

            unique_dates = sorted({t.get("date") for t in (results.get("trades") or []) if t.get("date")})
            dte_map = {}
            for d_str in unique_dates:
                d_dt = datetime.strptime(d_str, "%Y-%m-%d").replace(hour=10, minute=0)
                d_date = d_dt.date()
                dte_map[d_str] = {
                    "N": _next_dte("NIFTY", d_date, d_dt),
                    "S": _next_dte("SENSEX", d_date, d_dt),
                    "C": _next_dte("CRUDEOIL", d_date, d_dt),
                }
            results["expiryDteByDate"] = dte_map
        except Exception:
            results["expiryDteByDate"] = {}

        # Persist to quant_studio_state.json, last_backtest.json, and quant_studio_model.json
        try:
            state_file = REPORTS_DIR / "quant_studio_state.json"
            cur_state = {}
            if state_file.exists():
                with open(state_file, "r") as f:
                    cur_state = json.load(f)
            cur_state["parameters"] = params
            cur_state["last_backtest"] = results
            cur_state["last_updated"] = datetime.now().isoformat()
            with open(state_file, "w") as f:
                json.dump(cur_state, f, indent=2)

            bt_file = REPORTS_DIR / "last_backtest.json"
            with open(bt_file, "w") as f:
                json.dump(results, f, indent=2)

            model_file = REPORTS_DIR / "quant_studio_model.json"
            if model_file.exists():
                with open(model_file, "r") as f:
                    model_data = json.load(f)
            else:
                model_data = {}
            model_data["backtest_results"] = results
            model_data["summary"] = results.get("summary", {})
            model_data["trades"] = results.get("trades", [])
            with open(model_file, "w") as f:
                json.dump(model_data, f, indent=2)
        except Exception as err:
            pass

        return results
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Backtest engine error: {str(e)}")


@quant_router.get("/candles")
async def get_quant_candles(
    symbol: str = Query(..., description="Underlying or Option Contract symbol"),
    date: str = Query(..., description="Trading date YYYY-MM-DD")
) -> Dict[str, Any]:
    """
    Returns verified 1-minute historical candles for candlestick charting in Quant Studio.
    """
    clean_sym = symbol.strip().upper()
    date_str = date.strip()[:10]
    
    # MCX CRUDEOIL candles lookup
    if "CRUDE" in clean_sym:
        from trading_engine.backtest_engine.ai_trader_engine import AITraderBacktestEngine
        df = AITraderBacktestEngine.load_crude_candles(date_str, date_str, warmup_days=0)
        candles = []
        if not df.empty:
            day_df = df[df["datetime"].astype(str).str.startswith(date_str)]
            for _, r in day_df.iterrows():
                candles.append({
                    "time": str(r["datetime"])[:16],
                    "timestamp": str(r["datetime"]),
                    "open": float(r["open"]),
                    "high": float(r["high"]),
                    "low": float(r["low"]),
                    "close": float(r["close"]),
                    "volume": float(r.get("volume", 0))
                })
        return {"symbol": "CRUDEOIL", "date": date_str, "candles": candles}

    # If spot underlying requested
    if clean_sym in ["NIFTY", "NIFTY50", "BANKNIFTY", "SENSEX", "FINNIFTY"]:
        df = _backtest_engine.feeder.load_spot_candles(clean_sym, date_str, date_str)
        candles = []
        if not df.empty:
            for _, r in df.iterrows():
                t_val = r["timestamp"]
                t_str = t_val.strftime("%Y-%m-%d %H:%M") if hasattr(t_val, "strftime") else str(t_val)[:16]
                candles.append({
                    "time": t_str,
                    "open": float(r["open"]),
                    "high": float(r["high"]),
                    "low": float(r["low"]),
                    "close": float(r["close"]),
                    "volume": float(r.get("volume", 0))
                })
        return {"symbol": clean_sym, "date": date_str, "candles": candles}
    
    # Option contract candles
    candles = _backtest_engine.feeder.get_contract_day_candles(clean_sym, date_str)
    return {"symbol": clean_sym, "date": date_str, "candles": candles}


@quant_router.get("/backtest/logs")
async def get_backtest_logs() -> List[Dict[str, Any]]:
    """
    Returns persistent list of all executed backtests for the Dashboard Execution Log table.
    """
    logs = _load_persisted_logs()
    return logs


@quant_router.post("/backtest/logs")
async def save_backtest_log_entry(entry: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
    """
    Appends an execution log entry to the persistent store.
    """
    logs = _load_persisted_logs()
    logs.insert(0, entry)
    _save_persisted_logs(logs)
    return {"status": "ok", "total_logs": len(logs)}


@quant_router.get("/live/logs")
async def get_live_logs() -> List[Dict[str, Any]]:
    """
    Returns live trading execution log rows formatted with 'Trading Date (ME)/(WE)'.
    """
    # Load from engine state or persistent live log
    live_file = REPORTS_DIR / "live_execution_logs.json"
    if live_file.exists():
        try:
            return json.loads(live_file.read_text(encoding="utf-8"))
        except Exception:
            return []
    return []
