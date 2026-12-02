"""
Paper Simulation vs. Backtest Comparison Report Generator
=========================================================
Runs both Backtest (AITraderBacktestEngine) and Paper Simulation (PaperTradeDaemon)
on the exact same historical bar stream and outputs:
  1. Summary metrics comparison (Trades, Wins, Win Rate, Net PnL)
  2. Trade-by-trade alignment metrics (Entry Time, Exit Time, Contract match rate)
  3. Markdown report in reports/paper_vs_backtest_comparison.md
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from trading_engine.backtest_engine.ai_trader_engine import AITraderBacktestEngine
from trading_engine.backtest_engine.feeder import BacktestFeeder
from trading_engine.core.sync_switches import load_sync_switches
from trading_engine.live_engine.paper_trade_daemon import PaperTradeDaemon
from trading_engine.quant_core.option_pricing import estimate_option_premium, get_canonical_contract_info
from trading_engine.web import contract_data_manager as cdm

DEFAULT_CASES: List[Tuple[str, str, str, float]] = [
    ("NIFTY", "2026-10-12", "2026-10-13", 20000.0),
    ("SENSEX", "2026-11-12", "2026-11-13", 20000.0),
    ("CRUDEOIL", "2026-11-09", "2026-11-10", 50000.0),
]


def _cleanup_dynamic_csvs() -> None:
    bench_dir = ROOT / "trading_engine" / "data" / "ai_trader_benchmarks"
    for p in bench_dir.glob("*_dynamic_*.csv"):
        try:
            p.unlink()
        except Exception:
            pass


def _push_bus(contract: str, price: float) -> None:
    with cdm._price_bus_lock:
        entry = {"price": float(price), "epoch": time.time(), "ts": datetime.now().isoformat()}
        cdm._live_price_bus[contract] = entry
        cdm._live_price_bus[contract.upper()] = entry
        cdm._live_price_bus[contract.replace(" ", "").upper()] = entry


def run_backtest_case(symbol: str, date_from: str, date_to: str, capital: float) -> Dict[str, Any]:
    res = AITraderBacktestEngine.run({
        "symbol": symbol,
        "dateFrom": date_from,
        "dateTo": date_to,
        "capital": capital,
        "recomputeSignals": True,
        "maxTradesPerDay": 0,
    })
    s = res.get("summary", {})
    trades = []
    for t in res.get("trades", []):
        if isinstance(t, dict):
            trades.append({
                "date": t.get("date", ""),
                "entry_time": t.get("entryTime") or str(t.get("entry_time", ""))[-8:],
                "exit_time": t.get("exitTime") or str(t.get("exit_time", ""))[-8:],
                "contract": t.get("contract") or t.get("contract_symbol", ""),
                "exit_reason": t.get("reason") or t.get("exit_reason", ""),
                "net_pnl": float(t.get("net", t.get("net_pnl", t.get("net_pnl_inr", 0.0))) or 0.0),
            })
        else:
            trades.append({
                "date": getattr(t, "date", ""),
                "entry_time": getattr(t, "entry_time", ""),
                "exit_time": getattr(t, "exit_time", ""),
                "contract": getattr(t, "contract_symbol", ""),
                "exit_reason": getattr(t, "exit_reason", ""),
                "net_pnl": getattr(t, "net_pnl", 0.0),
            })
    return {
        "trades_count": s.get("totalTrades", len(trades)),
        "wins": s.get("wins", 0),
        "win_rate": s.get("winRate", 0.0),
        "net_pnl": s.get("netPnl", 0.0),
        "max_dd": s.get("maxDrawdown", 0.0),
        "trades": trades,
    }


def run_paper_case(symbol: str, date_from: str, date_to: str, capital: float) -> Dict[str, Any]:
    import trading_engine.quant_core.audit_logger as al_mod
    import trading_engine.live_engine.paper_trade_daemon as ptd_mod
    import trading_engine.quant_core.strategies.unified_ai_trader as uat_mod

    orig_audit = al_mod.log_trade_evaluation_decision
    al_mod.log_trade_evaluation_decision = lambda *a, **kw: None
    orig_b_bars = PaperTradeDaemon.bootstrap_bars_from_db
    orig_b_quotes = PaperTradeDaemon.bootstrap_indices_quotes
    PaperTradeDaemon.bootstrap_bars_from_db = lambda self: None
    PaperTradeDaemon.bootstrap_indices_quotes = lambda self: None

    try:
        d = PaperTradeDaemon.__new__(PaperTradeDaemon)
        d.__init__()
    finally:
        PaperTradeDaemon.bootstrap_bars_from_db = orig_b_bars
        PaperTradeDaemon.bootstrap_indices_quotes = orig_b_quotes

    d.equity_initial_capital = capital
    d.equity_capital = capital
    d.equity_available_capital = capital
    d.equity_blocked_capital = 0.0
    d.commodity_initial_capital = capital
    d.commodity_capital = capital
    d.commodity_available_capital = capital
    d.commodity_blocked_capital = 0.0
    d.trade_history = []
    d.active_trades = {}
    d._active_trade = None
    d.bar_history = {}
    d.save_state = lambda: None
    d._record_to_db = lambda rec: None
    d.is_market_open = lambda seg="NSE Cash": True
    d._subscribe_active_contract = lambda c: None
    d._unsubscribe_closed_contract = lambda c: None
    d._update_symbol_ml_score = lambda sym: None
    d.record_engine_event = lambda *a, **kw: None

    if symbol == "NIFTY":
        feeder = BacktestFeeder()
        warmup_start = (pd.to_datetime(date_from) - pd.Timedelta(days=7)).strftime("%Y-%m-%d")
        df = feeder.load_spot_candles("NIFTY", warmup_start, date_to)
        ts_col = "timestamp"
    elif symbol == "SENSEX":
        df = AITraderBacktestEngine.load_sensex_candles(date_from, date_to, warmup_days=7)
        ts_col = "dt" if "dt" in df.columns else "datetime"
    elif symbol == "CRUDEOIL":
        df = AITraderBacktestEngine.load_crude_candles(date_from, date_to, warmup_days=4)
        ts_col = "dt" if "dt" in df.columns else "datetime"
    else:
        al_mod.log_trade_evaluation_decision = orig_audit
        return {"trades_count": 0, "wins": 0, "win_rate": 0.0, "net_pnl": 0.0, "trades": []}

    if df.empty:
        al_mod.log_trade_evaluation_decision = orig_audit
        return {"trades_count": 0, "wins": 0, "win_rate": 0.0, "net_pnl": 0.0, "trades": []}

    df = df.copy()
    df["_dt"] = pd.to_datetime(df[ts_col])
    if df["_dt"].dt.tz is not None:
        df["_dt"] = df["_dt"].dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
    df["_date"] = df["_dt"].dt.strftime("%Y-%m-%d")

    warmup_df = df[df["_date"] < date_from]
    d.bar_history[symbol] = []
    for _, r in warmup_df.tail(1000).iterrows():
        d.bar_history[symbol].append({
            "timestamp": r["_dt"].strftime("%Y-%m-%d %H:%M:00"),
            "open": float(r["open"]),
            "high": float(r["high"]),
            "low": float(r["low"]),
            "close": float(r["close"]),
            "volume": int(r.get("volume", 0) or 0),
            "symbol": symbol,
        })

    # Allow offline theoretical pricing in simulation
    ptd_mod.REAL_DATA_PRICING_SOURCES.update({"BLACK_SCHOLES_GREEKS", "BLACK_SCHOLES_MODEL", "BLACK_76_MODEL"})
    uat_mod.REAL_DATA_PRICING_SOURCES.update({"BLACK_SCHOLES_GREEKS", "BLACK_SCHOLES_MODEL", "BLACK_76_MODEL"})

    seg_key = "commodity" if symbol == "CRUDEOIL" else "equity"
    eval_df = df[(df["_date"] >= date_from) & (df["_date"] <= date_to)]

    for _, r in eval_df.iterrows():
        dt_py = r["_dt"].to_pydatetime()
        o, h, l, c = float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])
        bar = {
            "timestamp": dt_py.strftime("%Y-%m-%d %H:%M:00"),
            "open": o, "high": h, "low": l, "close": c,
            "volume": int(r.get("volume", 0) or 0),
            "symbol": symbol,
        }

        pos = d.active_trades.get(seg_key)
        if pos:
            c_sym = pos["contract"]
            strike = float(pos["strike"])
            opt_type = pos["option_type"]
            for spot_px in (o, l, h, c):
                if not d.active_trades.get(seg_key):
                    break
                prem, _ = estimate_option_premium(symbol, spot_px, strike, opt_type, dt_py)
                _push_bus(c_sym, prem)
                d._evaluate_active_position_tick(c_sym, prem, dt_py)
                d._evaluate_active_position_tick(symbol, spot_px, dt_py)

        for ot in ("CE", "PE"):
            info = get_canonical_contract_info(symbol, c, "CALL" if ot == "CE" else "PUT", dt_py, otm_steps=0)
            prem, _ = estimate_option_premium(symbol, c, info["strike"], ot, dt_py)
            _push_bus(info["display_symbol"], prem)

        d._on_minute_candle_close(symbol, bar, dt_py + timedelta(minutes=1))

    al_mod.log_trade_evaluation_decision = orig_audit

    trades = []
    for t in d.trade_history:
        trades.append({
            "date": t.get("date", ""),
            "entry_time": t.get("entry_time", ""),
            "exit_time": t.get("exit_time", ""),
            "contract": t.get("contract", ""),
            "exit_reason": t.get("reason", t.get("exit_reason", "")),
            "net_pnl": float(t.get("net", t.get("net_pnl", 0.0))),
        })

    wins = sum(1 for t in trades if t["net_pnl"] > 0)
    net_pnl = round(sum(t["net_pnl"] for t in trades), 2)
    wr = round((wins / len(trades) * 100.0), 1) if trades else 0.0
    return {
        "trades_count": len(trades),
        "wins": wins,
        "win_rate": wr,
        "net_pnl": net_pnl,
        "trades": trades,
    }


def _alignment_stats(bt_trades: List[Dict[str, Any]], pp_trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compare entry time (HH:MM), exit time (HH:MM), and contract alignment."""
    bt_keys = [(t["date"], str(t["entry_time"])[:5]) for t in bt_trades]
    pp_keys = [(t["date"], str(t["entry_time"])[:5]) for t in pp_trades]
    matched_entry = len(set(bt_keys) & set(pp_keys))
    matched_contract = 0
    matched_exit = 0
    pp_by_key = {(t["date"], str(t["entry_time"])[:5]): t for t in pp_trades}
    for t in bt_trades:
        k = (t["date"], str(t["entry_time"])[:5])
        pt = pp_by_key.get(k)
        if pt:
            if str(t.get("contract", "")).strip() == str(pt.get("contract", "")).strip():
                matched_contract += 1
            if str(t.get("exit_time", ""))[:5] == str(pt.get("exit_time", ""))[:5]:
                matched_exit += 1
    total_ref = max(len(bt_trades), len(pp_trades), 1)
    return {
        "matched_entries": matched_entry,
        "matched_exits": matched_exit,
        "matched_contracts": matched_contract,
        "entry_match_pct": round(matched_entry / total_ref * 100.0, 1),
    }


def generate_report(symbols_filter: Optional[List[str]] = None, output_path: Optional[Path] = None) -> str:
    _cleanup_dynamic_csvs()
    switches = load_sync_switches()
    lines: List[str] = [
        "# Paper vs. Backtest Alignment & Performance Report",
        f"Generated: `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`",
        "",
        "## Summary Comparison",
        "",
        "| Symbol | Window | BT Trades / WR / Net PnL | Paper Trades / WR / Net PnL | Entry Match | Exit Match | Contract Match |",
        "| :--- | :--- | :--- | :--- | :---: | :---: | :---: |",
    ]

    details: List[str] = ["", "## Trade-by-Trade Alignment", ""]
    for sym, d1, d2, cap in DEFAULT_CASES:
        if symbols_filter and sym not in symbols_filter:
            continue
        bt = run_backtest_case(sym, d1, d2, cap)
        pp = run_paper_case(sym, d1, d2, cap)
        al = _alignment_stats(bt["trades"], pp["trades"])

        bt_str = f"`{bt['trades_count']}T / {bt['win_rate']}% / ₹{bt['net_pnl']:+,.2f}`"
        pp_str = f"`{pp['trades_count']}T / {pp['win_rate']}% / ₹{pp['net_pnl']:+,.2f}`"
        lines.append(
            f"| **{sym}** | `{d1}..{d2}` | {bt_str} | {pp_str} | "
            f"`{al['matched_entries']}` (`{al['entry_match_pct']}%`) | `{al['matched_exits']}` | `{al['matched_contracts']}` |"
        )

        details.append(f"### {sym} (`{d1}..{d2}`)")
        details.append("| Side | # | Date | Entry | Exit | Contract | Exit Reason | Net PnL |")
        details.append("| :--- | :-: | :--- | :--- | :--- | :--- | :--- | ---: |")
        for idx, t in enumerate(bt["trades"], 1):
            details.append(f"| BT | {idx} | {t['date']} | {t['entry_time']} | {t['exit_time']} | {t['contract']} | {t['exit_reason']} | ₹{t['net_pnl']:+,.2f} |")
        for idx, t in enumerate(pp["trades"], 1):
            details.append(f"| PP | {idx} | {t['date']} | {t['entry_time']} | {t['exit_time']} | {t['contract']} | {t['exit_reason']} | ₹{t['net_pnl']:+,.2f} |")
        details.append("")

    lines.extend(details)
    lines.extend(["## Active Sync Switches", "```json"])
    import json
    lines.append(json.dumps(switches, indent=2))
    lines.append("```")

    _cleanup_dynamic_csvs()
    report_text = "\n".join(lines) + "\n"
    out = output_path or (ROOT / "reports" / "paper_vs_backtest_comparison.md")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report_text, encoding="utf-8")
    return report_text


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Compare Paper Simulation vs Backtest")
    parser.add_argument("--symbols", nargs="*", help="Filter symbols e.g. NIFTY SENSEX CRUDEOIL")
    args = parser.parse_args()
    syms = [s.upper() for s in args.symbols] if args.symbols else None
    rep = generate_report(symbols_filter=syms)
    print(rep.split("## Trade-by-Trade Alignment")[0], flush=True)
