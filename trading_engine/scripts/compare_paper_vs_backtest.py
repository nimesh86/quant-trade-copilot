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


_MONTH_CODE = {
    "JAN": "1", "FEB": "2", "MAR": "3", "APR": "4", "MAY": "5", "JUN": "6",
    "JUL": "7", "AUG": "8", "SEP": "9", "OCT": "O", "NOV": "N", "DEC": "D",
}


def _display_to_canonical(sym: str, year: int) -> Optional[str]:
    """Convert 'NIFTY 08 DEC 25500 PE' -> 'NIFTY26D0825500PE'."""
    parts = sym.strip().upper().split()
    if len(parts) == 5 and parts[2] in _MONTH_CODE:
        base, dd, mmm, strike, ot = parts
        return f"{base}{str(year)[2:]}{_MONTH_CODE[mmm]}{dd}{strike}{ot}"
    return None


class _RealTickHelper:
    """Loads real option 1-min prices & raw ticks from TimescaleDB when available."""

    def __init__(self, symbol: str, date_from: str, date_to: str) -> None:
        self.symbol = symbol.upper()
        self.date_from = date_from
        self.date_to = date_to
        self.conn = None
        self.minute_prices: Dict[str, Dict[str, float]] = {}
        self.minute_open_prices: Dict[str, Dict[str, float]] = {}
        self.contract_ticks: Dict[str, List[Tuple[datetime, float]]] = {}
        self._year = int(date_from[:4])
        self._init()

    def _init(self) -> None:
        try:
            from trading_engine.backtest_engine.tick_replay import OptionTickReplayer
            rep = OptionTickReplayer()
            if not rep._ensure_conn() or rep._conn is None:
                return
            self.conn = rep._conn
            cur = self.conn.cursor()
            cur.execute(
                """
                SELECT time_bucket('1 minute', timestamp) AS bucket,
                       symbol,
                       first(price, timestamp) AS open_px,
                       last(price, timestamp) AS close_px
                FROM tick_data
                WHERE symbol LIKE %s
                  AND symbol ~ '(CE|PE)$'
                  AND timestamp >= %s::timestamp
                  AND timestamp <= (%s::timestamp + INTERVAL '1 day')
                GROUP BY bucket, symbol
                ORDER BY bucket ASC
                """,
                (f"{self.symbol}%", f"{self.date_from} 00:00:00+05:30", f"{self.date_to} 00:00:00+05:30"),
            )
            for bucket, c_sym, open_px, px in cur.fetchall():
                if hasattr(bucket, "tzinfo") and bucket.tzinfo is not None:
                    from zoneinfo import ZoneInfo
                    bucket = bucket.astimezone(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None)
                m_key = bucket.strftime("%Y-%m-%d %H:%M:00")
                if float(px) > 1.0:
                    self.minute_prices.setdefault(m_key, {})[c_sym] = float(px)
                if float(open_px) > 1.0:
                    self.minute_open_prices.setdefault(m_key, {})[c_sym] = float(open_px)
        except Exception:
            self.conn = None
            self.minute_prices = {}
            self.minute_open_prices = {}

    @property
    def has_data(self) -> bool:
        return bool(self.minute_prices or self.minute_open_prices)

    def push_minute(self, minute_key: str, use_open: bool = False) -> bool:
        src = self.minute_open_prices if use_open else self.minute_prices
        prices = src.get(minute_key)
        if not prices:
            return False
        for c_sym, px in prices.items():
            _push_bus(c_sym, px)
            can = _display_to_canonical(c_sym, self._year)
            if can:
                _push_bus(can, px)
        return True

    def get_ticks_for_contract(self, contract: str) -> List[Tuple[datetime, float]]:
        if contract in self.contract_ticks:
            return self.contract_ticks[contract]
        ticks: List[Tuple[datetime, float]] = []
        if self.conn is None:
            self.contract_ticks[contract] = ticks
            return ticks
        try:
            import re
            from zoneinfo import ZoneInfo
            _c_up = contract.strip().upper()
            m = re.search(r"\s(\d+)\s*(CE|PE)$", _c_up)
            if not m:
                m = re.search(r"^\D+\d{2}(?:[1-9OND]\d{2}|[A-Z]{3})(\d+)(CE|PE)$", _c_up)
            cur = self.conn.cursor()
            if m:
                strike_str, ot = m.group(1), m.group(2)
                cur.execute(
                    """
                    SELECT timestamp, price FROM tick_data
                    WHERE symbol LIKE %s AND symbol LIKE %s AND symbol LIKE %s
                      AND timestamp >= %s::timestamp
                      AND timestamp <= (%s::timestamp + INTERVAL '1 day')
                    ORDER BY timestamp ASC
                    """,
                    (f"{self.symbol}%", f"% {strike_str} %", f"%{ot}", f"{self.date_from} 00:00:00+05:30", f"{self.date_to} 00:00:00+05:30"),
                )
            else:
                cur.execute(
                    """
                    SELECT timestamp, price FROM tick_data
                    WHERE symbol = %s
                      AND timestamp >= %s::timestamp
                      AND timestamp <= (%s::timestamp + INTERVAL '1 day')
                    ORDER BY timestamp ASC
                    """,
                    (contract, f"{self.date_from} 00:00:00+05:30", f"{self.date_to} 00:00:00+05:30"),
                )
            ist = ZoneInfo("Asia/Kolkata")
            for ts, px in cur.fetchall():
                if hasattr(ts, "tzinfo") and ts.tzinfo is not None:
                    ts = ts.astimezone(ist).replace(tzinfo=None)
                ticks.append((ts, float(px)))
        except Exception:
            ticks = []
        existing_dates = {ts.strftime("%Y-%m-%d") for ts, _ in ticks}
        try:
            cur_d = datetime.strptime(self.date_from[:10], "%Y-%m-%d")
            end_d = datetime.strptime(self.date_to[:10], "%Y-%m-%d")
            can_sym = _display_to_canonical(contract, self._year) or contract
            while cur_d <= end_d:
                d_str = cur_d.strftime("%Y-%m-%d")
                if d_str not in existing_dates:
                    res = cdm.fetch_contract_candles(contract, target_date=d_str, db_engine=None)
                    raw_c = res.get("candles") or []
                    if not raw_c and can_sym != contract:
                        res = cdm.fetch_contract_candles(can_sym, target_date=d_str, db_engine=None)
                        raw_c = res.get("candles") or []
                    for c in raw_c:
                        t_str = str(c.get("time") or "")
                        if len(t_str) == 16:
                            t_str = f"{t_str}:00"
                        if not t_str.startswith(d_str):
                            continue
                        dt_c = datetime.strptime(t_str[:19], "%Y-%m-%d %H:%M:%S")
                        o_px = float(c.get("open") or c.get("close") or 0.0)
                        l_px = float(c.get("low") or o_px)
                        h_px = float(c.get("high") or o_px)
                        c_px = float(c.get("close") or o_px)
                        if o_px > 0:
                            from trading_engine.core.sync_switches import load_sync_switches
                            _trail_first = bool(load_sync_switches().get("e03_candle_replay_trail_first", True))
                            if _trail_first:
                                ticks.extend([
                                    (dt_c + timedelta(seconds=1), o_px),
                                    (dt_c + timedelta(seconds=15), h_px),
                                    (dt_c + timedelta(seconds=30), l_px),
                                    (dt_c + timedelta(seconds=45), c_px),
                                ])
                            else:
                                ticks.extend([
                                    (dt_c + timedelta(seconds=1), o_px),
                                    (dt_c + timedelta(seconds=15), l_px),
                                    (dt_c + timedelta(seconds=30), h_px),
                                    (dt_c + timedelta(seconds=45), c_px),
                                ])
                            c_mkey = dt_c.strftime("%Y-%m-%d %H:%M:00")
                            self.minute_prices.setdefault(c_mkey, {})[contract] = c_px
                            self.minute_open_prices.setdefault(c_mkey, {})[contract] = o_px
                cur_d += timedelta(days=1)
        except Exception:
            pass
        ticks.sort(key=lambda x: x[0])
        self.contract_ticks[contract] = ticks
        return ticks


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
                "exit_reason": t.get("exitReason") or t.get("exit_reason") or t.get("reason", ""),
                "entry_price": float(t.get("entry_price", t.get("entryRate", 0.0)) or 0.0),
                "exit_price": float(t.get("exit_price", t.get("exitRate", 0.0)) or 0.0),
                "target": float(t.get("target", 0.0) or 0.0),
                "sl": float(t.get("stop_loss", t.get("stopLoss", 0.0)) or 0.0),
                "lots": int(t.get("lots", 0) or 0),
                "units": int(t.get("units", 0) or 0),
                "gross_pnl": float(t.get("gross", t.get("gross_pnl_inr", 0.0)) or 0.0),
                "charges": float(t.get("charges", t.get("total_charges_inr", 0.0)) or 0.0),
                "net_pnl": float(t.get("net", t.get("net_pnl", t.get("net_pnl_inr", 0.0))) or 0.0),
            })
        else:
            trades.append({
                "date": getattr(t, "date", ""),
                "entry_time": getattr(t, "entry_time", ""),
                "exit_time": getattr(t, "exit_time", ""),
                "contract": getattr(t, "contract_symbol", ""),
                "exit_reason": getattr(t, "exit_reason", ""),
                "entry_price": float(getattr(t, "entry_price", 0.0) or 0.0),
                "exit_price": float(getattr(t, "exit_price", 0.0) or 0.0),
                "target": float(getattr(t, "target", 0.0) or 0.0),
                "sl": float(getattr(t, "stop_loss", 0.0) or 0.0),
                "lots": int(getattr(t, "lots", 0) or 0),
                "units": int(getattr(t, "units", 0) or 0),
                "gross_pnl": float(getattr(t, "gross_pnl", 0.0) or 0.0),
                "charges": float(getattr(t, "charges", 0.0) or 0.0),
                "net_pnl": float(getattr(t, "net_pnl", 0.0) or 0.0),
            })
    ending_cap = float(s.get("finalCapital", capital + sum(x["net_pnl"] for x in trades)))
    return {
        "trades_count": s.get("totalTrades", len(trades)),
        "wins": s.get("wins", 0),
        "win_rate": s.get("winRate", 0.0),
        "net_pnl": s.get("netPnl", 0.0),
        "max_dd": s.get("maxDrawdown", 0.0),
        "ending_capital": ending_cap,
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
    d.broker_adapters = {}
    d.broker_adapter = None
    try:
        with cdm._price_bus_lock:
            cdm._live_price_bus.clear()
    except Exception:
        pass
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
        feeder = BacktestFeeder()
        warmup_start = (pd.to_datetime(date_from) - pd.Timedelta(days=7)).strftime("%Y-%m-%d")
        df = feeder.load_spot_candles("SENSEX", warmup_start, date_to)
        if df.empty or len(df) < 30:
            df = AITraderBacktestEngine.load_sensex_candles(date_from, date_to, warmup_days=7)
            ts_col = "dt" if "dt" in df.columns else "datetime"
        else:
            ts_col = "timestamp"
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

    from trading_engine.core.trading_rules import get_warmup_bar_limits
    _, max_hist = get_warmup_bar_limits(symbol)
    warmup_df = df[df["_date"] < date_from]
    d.bar_history[symbol] = []
    for _, r in warmup_df.tail(max_hist).iterrows():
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

    seg_key = d._trade_segment_key({"symbol": symbol})
    eval_df = df[(df["_date"] >= date_from) & (df["_date"] <= date_to)]
    real_ticks = _RealTickHelper(symbol, date_from, date_to)

    for _, r in eval_df.iterrows():
        dt_py = r["_dt"].to_pydatetime()
        bar_close_dt = dt_py + timedelta(minutes=1)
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
            entry_dt_str = f"{pos.get('date', dt_py.strftime('%Y-%m-%d'))} {pos.get('entry_time', '00:00:00')}"
            try:
                entry_dt = datetime.strptime(entry_dt_str, "%Y-%m-%d %H:%M:%S")
            except Exception:
                entry_dt = dt_py

            ticks = real_ticks.get_ticks_for_contract(c_sym) if (real_ticks.has_data or symbol in ("NIFTY", "SENSEX")) else []
            bar_ticks = [(ts, px) for ts, px in ticks if dt_py <= ts < bar_close_dt and ts > entry_dt] if ticks else []
            if bar_ticks:
                for tick_ts, tick_px in bar_ticks:
                    if not d.active_trades.get(seg_key):
                        break
                    _push_bus(c_sym, tick_px)
                    d._evaluate_active_position_tick(c_sym, tick_px, tick_ts)
                if d.active_trades.get(seg_key):
                    d._evaluate_active_position_tick(symbol, c, dt_py + timedelta(seconds=59))
            elif not ticks:
                if "_sim_entry_prem_ref" not in pos:
                    spot_en = float(pos.get("spot_at_entry") or pos.get("entry_underlying") or o)
                    ref_prem, _ = estimate_option_premium(symbol, spot_en, strike, opt_type, entry_dt)
                    pos["_sim_entry_prem_ref"] = float(ref_prem)
                for idx, spot_px in enumerate((o, l, h, c)):
                    if not d.active_trades.get(seg_key):
                        break
                    tick_ts = dt_py + timedelta(seconds=15 * (idx + 1))
                    if tick_ts <= entry_dt:
                        tick_ts = entry_dt + timedelta(seconds=15 * (idx + 1))
                    prem_raw, _ = estimate_option_premium(symbol, spot_px, strike, opt_type, tick_ts)
                    prem = max(0.05, round(float(pos["entry_price"]) + (float(prem_raw) - pos["_sim_entry_prem_ref"]), 2))
                    _push_bus(c_sym, prem)
                    d._evaluate_active_position_tick(c_sym, prem, tick_ts)
                    d._evaluate_active_position_tick(symbol, spot_px, tick_ts)

        m_key = dt_py.strftime("%Y-%m-%d %H:%M:00")
        open_m_key = bar_close_dt.strftime("%Y-%m-%d %H:%M:00")
        if real_ticks.has_data:
            if not real_ticks.push_minute(open_m_key, use_open=True):
                real_ticks.push_minute(m_key, use_open=False)
        pushed_syms = (
            real_ticks.minute_open_prices.get(open_m_key)
            or real_ticks.minute_prices.get(m_key)
            or {}
        ) if real_ticks.has_data else {}
        for ot in ("CE", "PE"):
            info = get_canonical_contract_info(symbol, c, "CALL" if ot == "CE" else "PUT", dt_py, otm_steps=0)
            disp_s = info["display_symbol"]
            if disp_s not in pushed_syms:
                prem = 0.0
                if real_ticks.has_data or symbol in ("NIFTY", "SENSEX"):
                    tks = real_ticks.get_ticks_for_contract(disp_s)
                    open_tks = [px for ts, px in tks if bar_close_dt <= ts < (bar_close_dt + timedelta(minutes=1)) and px > 1.0]
                    if not open_tks:
                        open_tks = [px for ts, px in tks if bar_close_dt <= ts <= (bar_close_dt + timedelta(minutes=3)) and px > 1.0]
                    if open_tks:
                        prem = float(open_tks[0])
                    else:
                        m_tks = [px for ts, px in tks if dt_py <= ts < (dt_py + timedelta(minutes=1)) and px > 1.0]
                        if m_tks:
                            prem = float(m_tks[-1])
                if prem <= 0:
                    prem, _ = estimate_option_premium(symbol, c, info["strike"], ot, dt_py)
                _push_bus(disp_s, prem)
                if info.get("canonical_symbol"):
                    _push_bus(info["canonical_symbol"], prem)
                if symbol == "SENSEX":
                    exp_d = info.get("expiry_date")
                    if exp_d:
                        from datetime import date as _dt_date
                        ed = exp_d if isinstance(exp_d, _dt_date) else datetime.strptime(str(exp_d)[:10], "%Y-%m-%d").date()
                        _push_bus(f"SENSEX{str(ed.year)[2:]}{ed.month:02d}{ed.day:02d}{int(info['strike'])}{ot}", prem)

        d._on_minute_candle_close(symbol, bar, bar_close_dt)

    al_mod.log_trade_evaluation_decision = orig_audit

    trades = []
    for t in d.trade_history:
        trades.append({
            "date": t.get("date", ""),
            "entry_time": t.get("entry_time", ""),
            "exit_time": t.get("exit_time", ""),
            "contract": t.get("contract", ""),
            "exit_reason": t.get("reason", t.get("exit_reason", "")),
            "entry_price": float(t.get("entry_price", t.get("entry", 0.0)) or 0.0),
            "exit_price": float(t.get("exit_price", t.get("exit", 0.0)) or 0.0),
            "target": float(t.get("target", 0.0) or 0.0),
            "sl": float(t.get("sl", t.get("stop_loss", 0.0)) or 0.0),
            "lots": int(t.get("lots", 0) or 0),
            "units": int(t.get("units", 0) or 0),
            "gross_pnl": float(t.get("gross", t.get("gross_pnl", 0.0)) or 0.0),
            "charges": float(t.get("charges", t.get("total_charges", 0.0)) or 0.0),
            "net_pnl": float(t.get("net", t.get("net_pnl", 0.0)) or 0.0),
        })

    wins = sum(1 for t in trades if t["net_pnl"] > 0)
    net_pnl = round(sum(t["net_pnl"] for t in trades), 2)
    wr = round((wins / len(trades) * 100.0), 1) if trades else 0.0
    ending_cap = float(d.commodity_capital if seg_key == "commodity" else d.equity_capital)
    return {
        "trades_count": len(trades),
        "wins": wins,
        "win_rate": wr,
        "net_pnl": net_pnl,
        "ending_capital": ending_cap,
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


def evaluate_checklist_gates(
    symbol: str,
    side: str,
    trades: List[Dict[str, Any]],
    capital: float,
    ending_capital: Optional[float] = None,
) -> Tuple[List[Dict[str, str]], List[str]]:
    """Evaluate all config-driven gates from validation_acceptance_checklist.md and return item-level status."""
    from trading_engine.core.trading_rules import DEFAULT_SEGMENT_RULES, get_instrument_spec

    spec = get_instrument_spec(symbol)
    lot_size = int(spec.get("lot_size", 1))
    max_lots = int(spec.get("max_lots", 100))
    seg = spec.get("segment", "index")
    seg_rules = DEFAULT_SEGMENT_RULES.get(seg, {})
    blocked_slots = seg_rules.get("blocked_time_slots", [])
    streak_stop = int(seg_rules.get("loss_streak_stop", 3))

    checks: Dict[str, List[str]] = {
        "G1.1 Blocked Slots & Session Window": [],
        "G1.2 Strict Causality (exit > entry)": [],
        "G1.3 Hold-Duration vs PnL Plausibility": [],
        "G2.1 Target Hit Bound (gross > 0)": [],
        "G2.2 Stop Loss Hit Bound (gross < 0)": [],
        "G2.3 Trailing SL Bound (gross >= 0)": [],
        "G3.1 Lot-Size Multiple & Max Lots": [],
        "G3.2 Margin <= Available Capital": [],
        "G3.3 Ledger Conservation": [],
        "G4.1 Gross PnL == (exit - entry) * units": [],
        "G4.2 Net PnL == Gross PnL - Charges": [],
        "G5.1 No Overlapping Same-Segment Trades": [],
        "G5.2 Loss-Streak Hard Stop Respected": [],
    }

    prev_exit_dt: Optional[datetime] = None
    running_cap = float(capital)
    consec_losses_by_day: Dict[str, int] = {}

    for idx, t in enumerate(trades, 1):
        tag = f"{symbol} {side} #{idx}"
        d_str = str(t.get("date", "")).strip()
        en_s = str(t.get("entry_time", "")).strip()
        ex_s = str(t.get("exit_time", "")).strip()
        reason = str(t.get("exit_reason", ""))
        en_px = float(t.get("entry_price", 0.0) or 0.0)
        ex_px = float(t.get("exit_price", 0.0) or 0.0)
        lots = int(t.get("lots", 0) or 0)
        units = int(t.get("units", 0) or 0)
        gross = float(t.get("gross_pnl", 0.0) or 0.0)
        charges = float(t.get("charges", 0.0) or 0.0)
        net = float(t.get("net_pnl", 0.0) or 0.0)

        # Gate 1
        try:
            en_dt = datetime.strptime(f"{d_str} {en_s}", "%Y-%m-%d %H:%M:%S")
            ex_dt = datetime.strptime(f"{d_str} {ex_s}", "%Y-%m-%d %H:%M:%S")
            if ex_dt <= en_dt:
                checks["G1.2 Strict Causality (exit > entry)"].append(f"{tag}: {en_s} -> {ex_s}")
            if prev_exit_dt is not None and en_dt < prev_exit_dt:
                checks["G5.1 No Overlapping Same-Segment Trades"].append(f"{tag}: {en_dt} < {prev_exit_dt}")
            prev_exit_dt = ex_dt
            hold_secs = (ex_dt - en_dt).total_seconds()
            if hold_secs < 5 and abs(net) > max(capital * 0.10, 5000.0):
                checks["G1.3 Hold-Duration vs PnL Plausibility"].append(f"{tag}: ₹{net:+,.2f} in {hold_secs:.1f}s")
        except Exception:
            checks["G1.2 Strict Causality (exit > entry)"].append(f"{tag}: invalid ts ({d_str} {en_s} -> {ex_s})")

        en_hhmm = en_s[:5]
        for slot in blocked_slots:
            if len(slot) == 2 and slot[0] <= en_hhmm < slot[1]:
                checks["G1.1 Blocked Slots & Session Window"].append(f"{tag}: {en_hhmm} in {slot}")

        # Gate 2
        if "Target Hit" in reason and gross <= 0:
            checks["G2.1 Target Hit Bound (gross > 0)"].append(f"{tag}: gross ₹{gross:+,.2f}")
        if "Stop Loss Hit" in reason and gross >= 0:
            checks["G2.2 Stop Loss Hit Bound (gross < 0)"].append(f"{tag}: gross ₹{gross:+,.2f}")
        if "Trailing SL" in reason and gross < 0:
            checks["G2.3 Trailing SL Bound (gross >= 0)"].append(f"{tag}: gross ₹{gross:+,.2f}")

        # Gate 3
        if units > 0:
            if units % lot_size != 0 or lots < 1 or lots > max_lots:
                checks["G3.1 Lot-Size Multiple & Max Lots"].append(f"{tag}: lots={lots}, units={units}, lot_size={lot_size}")
            if en_px > 0 and (en_px * units) > (running_cap + 1.0):
                checks["G3.2 Margin <= Available Capital"].append(f"{tag}: margin ₹{en_px*units:,.2f} > cap ₹{running_cap:,.2f}")
        running_cap += net

        # Gate 4
        if units > 0 and en_px > 0 and ex_px > 0:
            exp_gross = round((ex_px - en_px) * units, 2)
            # Allow small rounding/slippage tolerance when exit_price is raw or slipped
            if abs(exp_gross - gross) > max(5.0, abs(exp_gross) * 0.02):
                checks["G4.1 Gross PnL == (exit - entry) * units"].append(f"{tag}: got ₹{gross:,.2f}, exp ₹{exp_gross:,.2f}")
        if charges < 0 or abs((gross - charges) - net) > 1.0:
            checks["G4.2 Net PnL == Gross PnL - Charges"].append(f"{tag}: gross={gross}, chg={charges}, net={net}")

        # Gate 5: loss streak
        cur_streak = consec_losses_by_day.get(d_str, 0)
        if cur_streak >= streak_stop:
            checks["G5.2 Loss-Streak Hard Stop Respected"].append(f"{tag}: entered after {cur_streak} consecutive losses on {d_str}")
        consec_losses_by_day[d_str] = (cur_streak + 1) if net < 0 else 0

    if ending_capital is not None:
        exp_end = round(capital + sum(float(t.get("net_pnl", 0.0) or 0.0) for t in trades), 2)
        if abs(ending_capital - exp_end) > 2.0:
            checks["G3.3 Ledger Conservation"].append(f"{symbol} {side}: end ₹{ending_capital:,.2f} != exp ₹{exp_end:,.2f}")

    rows: List[Dict[str, str]] = []
    all_failures: List[str] = []
    for item, errs in checks.items():
        status = "PASS" if not errs else "FAIL"
        detail = f"{len(trades)} trades checked" if not errs else "; ".join(errs[:3])
        rows.append({"item": item, "status": status, "detail": detail})
        all_failures.extend(errs)
    return rows, all_failures


def validate_trades_against_checklist(
    symbol: str,
    side: str,
    trades: List[Dict[str, Any]],
    capital: float,
    ending_capital: Optional[float] = None,
) -> List[str]:
    """Compatibility wrapper returning flat failure list."""
    _, failures = evaluate_checklist_gates(symbol, side, trades, capital, ending_capital=ending_capital)
    return failures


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
    all_failures: List[str] = []
    checklist_rows: List[str] = [
        "",
        "## Validation Checklist Status",
        "",
        "| Run | Checklist Item | Status | Evidence |",
        "| :--- | :--- | :---: | :--- |",
    ]
    for sym, d1, d2, cap in DEFAULT_CASES:
        if symbols_filter and sym not in symbols_filter:
            continue
        bt = run_backtest_case(sym, d1, d2, cap)
        pp = run_paper_case(sym, d1, d2, cap)
        al = _alignment_stats(bt["trades"], pp["trades"])

        for side_lbl, res_obj in (("BT", bt), ("PP", pp)):
            rows, errs = evaluate_checklist_gates(sym, side_lbl, res_obj["trades"], cap, ending_capital=res_obj.get("ending_capital"))
            all_failures.extend(errs)
            for row in rows:
                badge = "✅ PASS" if row["status"] == "PASS" else "❌ FAIL"
                checklist_rows.append(f"| `{sym} {side_lbl}` | {row['item']} | {badge} | {row['detail']} |")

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

    lines.extend(checklist_rows)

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
