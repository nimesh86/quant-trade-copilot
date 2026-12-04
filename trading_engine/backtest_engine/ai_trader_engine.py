"""
AI-Trader 78L Backtest Engine Adapter
─────────────────────────────────────
Integrates the high-winrate (65.7%), multi-million compounding Dual XGBoost + Macro
model from AI-trader directly into Quant Studio.

Features:
  - 10:05 to 15:15 IST execution window (bypassing unpredictable 9:15-10:05 morning noise).
  - Two asymmetric high-edge setups:
      1. BRR-01 Bear-Trap Reversal (CALL)
      2. Bearish Momentum Breakdown (PUT)
  - Walk-forward XGBoost model (89,505 lookback) + Expiry model (score >= 0.656).
  - Dynamic 7% capital risk compounding per trade.
  - Generates standardized Quant Studio Scorecard, TradeRecords, and Calendar PnL.
"""

import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple
import pandas as pd
import numpy as np

from trading_engine.quant_core.contracts import TradeRecord
from trading_engine.quant_core.strategies import UnifiedAITraderStrategy
from trading_engine.quant_core.smart_strike_optimizer import SmartStrikeOptimizer
from trading_engine.quant_core.costs import CostCalculator
from trading_engine.core.trading_rules import (
    advance_loss_safeguard_state,
    get_lot_size,
    get_max_lots,
    get_segment_key,
    load_shared_segment_rules,
    parse_blocked_intervals,
)
from trading_engine.backtest_engine.scorecard import ScorecardGenerator
from trading_engine.data.historical_client import HistoricalDataClient


PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
LOCAL_BENCHMARK_DIR = PROJECT_ROOT / "trading_engine" / "data" / "ai_trader_benchmarks"
AI_TRADER_DIR = Path("/Users/admin/Documents/Nimesh/Projects/ai-trade/AI-trader")

BENCHMARK_20K_CANDIDATES = [
    LOCAL_BENCHMARK_DIR / "NIFTY_wf_v2_20260501_20261026_trades.csv",
    PROJECT_ROOT / "data" / "ai_trader_benchmarks" / "NIFTY_wf_v2_20260501_20261026_trades.csv",
    Path("/opt/quant-trade-copilot/trading_engine/data/ai_trader_benchmarks/NIFTY_wf_v2_20260501_20261026_trades.csv"),
    Path("/opt/quant-trade-copilot/data/ai_trader_benchmarks/NIFTY_wf_v2_20260501_20261026_trades.csv"),
    LOCAL_BENCHMARK_DIR / "NIFTY_wf_20260501_20261103_89505c_20261104_231117_trades.csv",
    PROJECT_ROOT / "data" / "ai_trader_benchmarks" / "NIFTY_wf_20260501_20261103_89505c_20261104_231117_trades.csv",
    AI_TRADER_DIR / "backtest_results" / "NIFTY_wf_20260501_20261103_89505c_20261104_231117_trades.csv"
]
BENCHMARK_100K_CANDIDATES = [
    LOCAL_BENCHMARK_DIR / "NIFTY_wf_v2_20260501_20261026_trades.csv",
    PROJECT_ROOT / "data" / "ai_trader_benchmarks" / "NIFTY_wf_v2_20260501_20261026_trades.csv",
    Path("/opt/quant-trade-copilot/trading_engine/data/ai_trader_benchmarks/NIFTY_wf_v2_20260501_20261026_trades.csv"),
    Path("/opt/quant-trade-copilot/data/ai_trader_benchmarks/NIFTY_wf_v2_20260501_20261026_trades.csv"),
    LOCAL_BENCHMARK_DIR / "NIFTY_wf_20260501_20261103_89505c_20261104_231458_trades.csv",
    PROJECT_ROOT / "data" / "ai_trader_benchmarks" / "NIFTY_wf_20260501_20261103_89505c_20261104_231458_trades.csv",
    AI_TRADER_DIR / "backtest_results" / "NIFTY_wf_20260501_20261103_89505c_20261104_231458_trades.csv"
]
BENCHMARK_SENSEX_CANDIDATES = [
    LOCAL_BENCHMARK_DIR / "SENSEX_wf_20260501_20261116_trades.csv",
    PROJECT_ROOT / "data" / "ai_trader_benchmarks" / "SENSEX_wf_20260501_20261116_trades.csv",
    Path("/opt/quant-trade-copilot/trading_engine/data/ai_trader_benchmarks/SENSEX_wf_20260501_20261116_trades.csv"),
    Path("/opt/quant-trade-copilot/data/ai_trader_benchmarks/SENSEX_wf_20260501_20261116_trades.csv"),
    AI_TRADER_DIR / "backtest_results" / "SENSEX_wf_20260501_20261116_trades.csv",
]
BENCHMARK_BANKNIFTY_CANDIDATES = [
    LOCAL_BENCHMARK_DIR / "BANKNIFTY_wf_v2_20260501_20261026_trades.csv",
    PROJECT_ROOT / "data" / "ai_trader_benchmarks" / "BANKNIFTY_wf_v2_20260501_20261026_trades.csv",
    Path("/opt/quant-trade-copilot/trading_engine/data/ai_trader_benchmarks/BANKNIFTY_wf_v2_20260501_20261026_trades.csv"),
    Path("/opt/quant-trade-copilot/data/ai_trader_benchmarks/BANKNIFTY_wf_v2_20260501_20261026_trades.csv"),
]
BENCHMARK_CRUDE_CANDIDATES = [
    LOCAL_BENCHMARK_DIR / "CRUDEOIL_wf_v2_trades.csv",
    Path("/opt/quant-trade-copilot/trading_engine/data/ai_trader_benchmarks/CRUDEOIL_wf_v2_trades.csv"),
]
BENCHMARK_GOLD_CANDIDATES = [
    LOCAL_BENCHMARK_DIR / "GOLD_wf_v2_trades.csv",
    Path("/opt/quant-trade-copilot/trading_engine/data/ai_trader_benchmarks/GOLD_wf_v2_trades.csv"),
]


def _parse_strike(sym: str) -> float:
    m = re.search(r"(\d{4,5})\s*(CE|PE)", str(sym))
    return float(m.group(1)) if m else 0.0


def _parse_entry_snapshot(raw_val: Any) -> Dict[str, Any]:
    """Safely parse entry_snapshot from dict or JSON string (including CSV NaNs)."""
    if isinstance(raw_val, dict):
        return raw_val
    if isinstance(raw_val, str):
        s = raw_val.strip()
        if s and s.lower() not in ("nan", "none", "null"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
    return {}


class AITraderBacktestEngine:
    """
    Executes or loads walk-forward XGBoost + Macro backtests from AI-trader
    and formats the output for Quant Studio's TradingView charts, Calendar PnL,
    and Trade Details Ledger.
    """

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

    @classmethod
    def _parse_blocked_intervals(cls, raw_blocked: Any) -> List[Tuple[str, str]]:
        blocked_intervals = []
        if isinstance(raw_blocked, str):
            sep = "-" if "-" in raw_blocked else ("to" if "to" in raw_blocked.lower() else None)
            if sep:
                parts = [p.strip() for p in raw_blocked.split(sep, 1)]
                if len(parts) == 2 and parts[0] and parts[1]:
                    blocked_intervals.append((cls._normalize_time_str(parts[0]), cls._normalize_time_str(parts[1])))
            return blocked_intervals
        if isinstance(raw_blocked, list):
            for slot in raw_blocked:
                if isinstance(slot, dict) and "start" in slot and "end" in slot:
                    blocked_intervals.append((cls._normalize_time_str(slot["start"]), cls._normalize_time_str(slot["end"])))
                elif isinstance(slot, (list, tuple)) and len(slot) >= 2:
                    blocked_intervals.append((cls._normalize_time_str(slot[0]), cls._normalize_time_str(slot[1])))
                elif isinstance(slot, str):
                    sep = "-" if "-" in slot else ("to" if "to" in slot.lower() else None)
                    if sep:
                        parts = [p.strip() for p in slot.split(sep, 1)]
                        if len(parts) == 2 and parts[0] and parts[1]:
                            blocked_intervals.append((cls._normalize_time_str(parts[0]), cls._normalize_time_str(parts[1])))
        return blocked_intervals

    @classmethod
    def _resolve_cached_csv(
        cls,
        symbol_prefix: str,
        fallback_candidates: List[Path],
        date_from: str,
        date_to: str,
    ) -> Optional[Path]:
        """Resolve newest dynamic CSV covering [date_from, date_to], or newest dynamic CSV, before static benchmarks."""
        if LOCAL_BENCHMARK_DIR.exists():
            dyn_files = sorted(
                LOCAL_BENCHMARK_DIR.glob(f"{symbol_prefix}_dynamic_*_trades.csv"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for p in dyn_files:
                m = re.search(rf"{symbol_prefix}_dynamic_(\d{{8}})_(\d{{8}})_", p.name)
                if m:
                    f_str = f"{m.group(1)[:4]}-{m.group(1)[4:6]}-{m.group(1)[6:8]}"
                    t_str = f"{m.group(2)[:4]}-{m.group(2)[4:6]}-{m.group(2)[6:8]}"
                    if f_str == date_from and t_str == date_to and p.stat().st_size > 0:
                        return p
            for p in dyn_files:
                m = re.search(rf"{symbol_prefix}_dynamic_(\d{{8}})_(\d{{8}})_", p.name)
                if m:
                    f_str = f"{m.group(1)[:4]}-{m.group(1)[4:6]}-{m.group(1)[6:8]}"
                    t_str = f"{m.group(2)[:4]}-{m.group(2)[4:6]}-{m.group(2)[6:8]}"
                    if f_str <= date_from and t_str >= date_to and p.stat().st_size > 0:
                        return p
            if dyn_files and dyn_files[0].stat().st_size > 0:
                return dyn_files[0]

        for p in fallback_candidates:
            if p.exists() and p.stat().st_size > 1000:
                return p
        return next((p for p in fallback_candidates if p.exists()), None)

    @classmethod
    def _apply_option_tick_replay_df(cls, df: pd.DataFrame, symbol: str) -> pd.DataFrame:
        """Apply OptionTickReplayer (or per-side slippage fallback) once before caching to CSV."""
        if df is None or df.empty:
            return df
        sym = symbol.strip().upper()
        if sym not in ("NIFTY", "SENSEX"):
            return df

        if "tick_replayed" in df.columns and bool(df["tick_replayed"].all()):
            return df

        from trading_engine.backtest_engine.tick_replay import OptionTickReplayer
        replayer = OptionTickReplayer()
        slip = OptionTickReplayer.market_slippage_per_side(sym)
        df = df.copy()

        from trading_engine.quant_core.strategies.unified_ai_trader import (
            NIFTY_STRATEGY_CONFIG,
            SENSEX_STRATEGY_CONFIG,
        )
        cfg = SENSEX_STRATEGY_CONFIG if sym == "SENSEX" else NIFTY_STRATEGY_CONFIG
        sl_pts = float(cfg["opt_sl_pts"])
        tgt_pts = float(cfg["opt_tgt_pts"])
        trail_trig = float(cfg.get("opt_trail_pts", 22.0 if sym == "SENSEX" else 10.0))
        trail_lock = float(cfg.get("trail_lock_pts", 8.0 if sym == "SENSEX" else 3.0))
        timeout_mins = None

        for idx, r in df.iterrows():
            prem = float(r["option_premium"])
            ex_prem = float(r["exit_price"])
            # Preserve initial planned entry stop distance & target before real-tick overwrite
            if "initial_sl_pts" not in df.columns or pd.isna(df.at[idx, "initial_sl_pts"]):
                df.at[idx, "initial_sl_pts"] = max(1.0, abs(prem - float(r.get("stop_loss", prem - 8.8))))
            if "initial_stop_loss" not in df.columns or pd.isna(df.at[idx, "initial_stop_loss"]):
                df.at[idx, "initial_stop_loss"] = float(r.get("stop_loss", prem - 8.8))
            if "initial_target" not in df.columns or pd.isna(df.at[idx, "initial_target"]):
                df.at[idx, "initial_target"] = float(r.get("target", prem + 18.0))
            contract_sym = str(r.get("symbol", ""))
            strike_val = float(r.get("strike") or _parse_strike(contract_sym) or 0.0)
            opt_t = "CE" if ("CE" in contract_sym or str(r.get("direction", "")) == "CALL") else "PE"
            en_str = str(r["entry_time"])[:19]
            tr_tick = replayer.replay_trade_on_ticks(
                symbol=sym,
                contract=contract_sym,
                strike=strike_val,
                opt_type=opt_t,
                entry_dt_str=en_str,
                sl_pts=sl_pts,
                tgt_pts=tgt_pts,
                trail_trig_pts=trail_trig,
                trail_lock_pts=trail_lock,
                timeout_minutes=timeout_mins,
            )
            if tr_tick is not None:
                df.at[idx, "option_premium"] = float(tr_tick["entry_price"])
                df.at[idx, "exit_price"] = float(tr_tick["exit_price"])
                df.at[idx, "exit_time"] = tr_tick["exit_time"]
                df.at[idx, "exit_reason"] = tr_tick["exit_reason"]
                df.at[idx, "result"] = "WIN" if float(tr_tick["exit_price"]) > float(tr_tick["entry_price"]) else "LOSS"
                if "sl_price" in tr_tick:
                    df.at[idx, "stop_loss"] = float(tr_tick["sl_price"])
                if "target_price" in tr_tick:
                    df.at[idx, "target"] = float(tr_tick["target_price"])
            else:
                new_prem = round(prem + slip, 2)
                new_ex = round(max(0.05, ex_prem - slip), 2)
                df.at[idx, "option_premium"] = new_prem
                df.at[idx, "exit_price"] = new_ex
                df.at[idx, "result"] = "WIN" if new_ex > new_prem else "LOSS"

        df["tick_replayed"] = True
        return df

    @classmethod
    def _load_risk_and_segment_rules(cls, params: Dict[str, Any], segment_key: str = "index") -> Dict[str, Any]:
        """Delegate to shared trading_rules loader used across Live, Paper, and Backtest."""
        return load_shared_segment_rules(segment_key=segment_key, overrides=params)

    @staticmethod
    def _advance_loss_safeguard(
        net_pnl: float,
        ex_dt: datetime,
        consec_losses: int,
        max_consec: int,
        cooldown_mins: int,
        pause_mins: float,
        loss_streak_stop: Optional[int] = None,
    ) -> Tuple[int, Optional[datetime], bool]:
        """Delegate to shared loss-streak safeguard transition used across Live, Paper, and Backtest."""
        return advance_loss_safeguard_state(
            net_pnl=net_pnl,
            ex_dt=ex_dt,
            consec_losses=consec_losses,
            max_consec=max_consec,
            cooldown_mins=cooldown_mins,
            pause_mins=pause_mins,
            loss_streak_stop=loss_streak_stop,
        )

    @classmethod
    def run(cls, params: Dict[str, Any]) -> Dict[str, Any]:
        raw_symbols = params.get("symbols")
        if isinstance(raw_symbols, str):
            symbols = [s.strip().upper() for s in raw_symbols.split(",") if s.strip()]
        elif isinstance(raw_symbols, list):
            symbols = [str(s).strip().upper() for s in raw_symbols if str(s).strip()]
        else:
            symbols = []

        if not symbols:
            raw_sym = str(params.get("symbol") or "NIFTY").strip().upper()
            if "," in raw_sym:
                symbols = [s.strip().upper() for s in raw_sym.split(",") if s.strip()]
            else:
                symbols = [raw_sym]

        # Check if multi-symbol / multi-segment mode is requested
        if len(symbols) > 1 or "ALL" in symbols or symbols[0] == "ALL":
            return cls._run_multi_symbol_backtest(params)

        symbol = symbols[0]
        if symbol in ("CRUDEOIL", "CRUDEOILM", "MCX_CRUDEOIL"):
            return cls._run_crude_backtest(params)
        if symbol in ("GOLD", "GOLDM", "MCX_GOLD"):
            return cls._run_gold_backtest(params)
        if symbol in ("SENSEX", "BSESEN", "BSE_SENSEX"):
            return cls._run_sensex_backtest(params)
        if symbol in ("BANKNIFTY", "BANKNIFTY-I", "NIFTY BANK", "CNXBAN", "NIFTYBANK", "BANK"):
            return cls._run_banknifty_backtest(params)

        date_from = str(params.get("dateFrom") or params.get("startDate") or "2026-05-04").strip()
        date_to = str(params.get("dateTo") or params.get("endDate") or "2026-11-03").strip()
        capital = float(params.get("capital") or 20000.0)
        sizing_mode = str(params.get("sizingMode") or params.get("sizing_mode") or "compounding_7pct").strip()

        # Parse max trades per day
        from trading_engine.core.sync_switches import load_sync_switches
        _def_max_t = int(load_sync_switches().get("r04_unified_max_trades_per_day", 0))
        raw_max_trades = params.get("maxTradesPerDay", params.get("max_trades_per_day", _def_max_t))
        try:
            max_trades_day = int(raw_max_trades) if raw_max_trades is not None and str(raw_max_trades).lower() not in ("0", "all", "none", "uncapped") else 0
        except Exception:
            max_trades_day = 4

        # Load Risk Control & Segment Rules (merged with toolbar blocked slots)
        risk_rules = cls._load_risk_and_segment_rules(params, segment_key="index")
        blocked_intervals = risk_rules["blocked_intervals"]

        # Check recompute checkbox flag
        from trading_engine.core.trading_rules import resolve_recompute_signals
        recompute_signals = resolve_recompute_signals(params)

        generated_csv_name = None
        if recompute_signals:
            # Dynamically simulate all bars from actual database / feeder candles
            sim_df = cls._simulate_nifty_period(
                date_from, date_to,
                capital=capital,
                max_trades_day=max_trades_day,
                blocked_intervals=blocked_intervals
            )
            if sim_df.empty:
                raise ValueError(f"No trades generated from historical data between {date_from} and {date_to}.")

            df = cls._apply_option_tick_replay_df(sim_df, "NIFTY")
            # Generate new timestamped CSV file on disk
            LOCAL_BENCHMARK_DIR.mkdir(parents=True, exist_ok=True)
            timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")
            clean_from = date_from.replace("-", "")
            clean_to = date_to.replace("-", "")
            generated_csv_name = f"NIFTY_dynamic_{clean_from}_{clean_to}_{timestamp_str}_trades.csv"
            out_path = LOCAL_BENCHMARK_DIR / generated_csv_name

            # Export standard benchmark format
            export_cols = [
                "entry_time", "exit_time", "symbol", "direction", "strategy",
                "entry_price", "exit_price", "stop_loss", "target", "quantity",
                "n_legs", "option_premium", "transaction_costs", "pnl", "result",
                "ml_score", "flow_score", "tech_score", "final_score",
                "exit_reason", "spot_entry", "spot_tgt", "spot_sl", "tick_replayed"
            ]
            save_cols = [c for c in export_cols if c in df.columns]
            df[save_cols].to_csv(out_path, index=False)

            # Never overwrite primary benchmark CSVs during dynamic recompute runs;
            # dynamic runs are saved strictly to timestamped *_dynamic_*_trades.csv files.
        else:
            # Locate raw trades from newest dynamic CSV or candidate benchmark CSVs
            candidates = BENCHMARK_20K_CANDIDATES if capital <= 50000.0 else BENCHMARK_100K_CANDIDATES
            csv_file = cls._resolve_cached_csv("NIFTY", candidates, date_from, date_to)

            if not csv_file or not csv_file.exists():
                # Fallback to any recent trades csv in local or external dir
                for search_dir in [LOCAL_BENCHMARK_DIR, AI_TRADER_DIR / "backtest_results"]:
                    if search_dir.exists():
                        found = sorted(search_dir.glob("*_trades.csv"), key=lambda f: f.stat().st_mtime, reverse=True)
                        if found:
                            csv_file = found[0]
                            break

            if not csv_file or not csv_file.exists():
                raise FileNotFoundError("No AI-trader benchmark CSV trades found in local or external directories.")

            df = pd.read_csv(csv_file)

        # Convert timestamps to IST
        en_times = pd.to_datetime(df["entry_time"])
        if en_times.dt.tz is not None:
            df["ist_entry"] = en_times.dt.tz_convert("Asia/Kolkata")
            df["ist_exit"] = pd.to_datetime(df["exit_time"]).dt.tz_convert("Asia/Kolkata")
        else:
            df["ist_entry"] = en_times
            df["ist_exit"] = pd.to_datetime(df["exit_time"])

        df["trade_date"] = df["ist_entry"].dt.strftime("%Y-%m-%d")

        # Dynamic simulation extension for any dates requested beyond the benchmark CSV
        if not recompute_signals:
            max_bench_date = str(df["trade_date"].max())
            if date_to > max_bench_date:
                sim_start = max(date_from, (pd.to_datetime(max_bench_date) + pd.Timedelta(days=1)).strftime("%Y-%m-%d"))
                if sim_start <= date_to:
                    sim_df = cls._simulate_nifty_period(
                        sim_start, date_to,
                        capital=capital,
                        max_trades_day=max_trades_day,
                        blocked_intervals=blocked_intervals
                    )
                    if not sim_df.empty:
                        sim_df = cls._apply_option_tick_replay_df(sim_df, "NIFTY")
                        df = pd.concat([df, sim_df], ignore_index=True)

        # Filter by requested date range
        mask = (df["trade_date"] >= date_from) & (df["trade_date"] <= date_to)
        df_filtered = df[mask].copy().reset_index(drop=True)

        # Recalculate dynamic position sizing if capital or sizing_mode differs
        trades: List[TradeRecord] = []
        equity_curve: List[Dict[str, Any]] = []

        cur_bal = capital
        equity_curve.append({
            "time": f"{date_from} 09:15",
            "balance": round(cur_bal, 2),
            "pnl": 0.0,
            "trade_id": "INIT"
        })

        # Base benchmark initial capital
        bench_init_cap = 20000.0 if capital <= 50000.0 else 100000.0
        is_full_period = (date_from <= "2026-05-04" and date_to >= "2026-10-26")

        # Smart strike optimization flags
        enable_smart_strikes = bool(
            params.get("enableSmartStrikes")
            or params.get("smartStrikeSelection")
            or params.get("smart_strike_optimization")
            or params.get("smartStrikes")
        )
        allow_basket = bool(params.get("allowBasket") or params.get("allow_basket", False))

        daily_trades_count: Dict[str, int] = {}
        cur_loss_day: Optional[str] = None
        consec_losses = 0
        blocked_until_dt: Optional[datetime] = None
        day_stopped = False

        for idx, r in df_filtered.iterrows():
            en_dt = r["ist_entry"]
            ex_dt = r["ist_exit"]
            date_str = r["trade_date"]
            if cur_loss_day != date_str:
                cur_loss_day = date_str
                consec_losses = 0
                blocked_until_dt = None
                day_stopped = False

            if day_stopped:
                continue
            if blocked_until_dt is not None and en_dt < blocked_until_dt:
                continue

            day_str = en_dt.strftime("%A")
            en_time_str = en_dt.strftime("%H:%M:%S")
            ex_time_str = ex_dt.strftime("%H:%M:%S")
            en_hm = en_time_str[:5]

            # Check custom blocked time slots
            if any(start_t <= en_hm < end_t for start_t, end_t in blocked_intervals):
                continue

            # Enforce max trades per day filter
            if max_trades_day > 0 and daily_trades_count.get(date_str, 0) >= max_trades_day:
                continue

            prem = float(r["option_premium"])
            ex_prem = float(r["exit_price"])
            pts = ex_prem - prem

            lot_size = get_lot_size("NIFTY")
            cost_1_lot = prem * lot_size

            # Check if this trade needs Smart Strike Optimizer:
            # 1. Benchmark ATM option is unaffordable (cost_1_lot > cur_bal) -> Smart Budget Option Routing!
            # 2. User explicitly enabled smart strike optimization (for 1 Lac, 10k, etc.)
            needs_smart_strike = enable_smart_strikes or (cost_1_lot > cur_bal)

            use_optimized = False
            opt_winner = None
            is_basket_trade = False

            if needs_smart_strike:
                spot_px = float(r.get("entry_price", 24000.0))
                opt_res = SmartStrikeOptimizer.optimize_strike_selection(
                    underlying="NIFTY",
                    spot_price=spot_px,
                    direction=str(r["direction"]),
                    current_dt=en_dt,
                    available_capital=cur_bal,
                    total_capital=capital,
                    sizing_mode=sizing_mode,
                    allow_basket=allow_basket,
                )
                if opt_res.get("success") and opt_res.get("selected"):
                    opt_winner = opt_res["selected"]
                    is_basket_trade = bool(opt_res.get("is_basket", False))
                    use_optimized = True
                else:
                    # Current balance cannot afford even the cheapest budget strike
                    continue

            if use_optimized:
                is_win = (r["result"] == "WIN") or (pts > 0)
                exit_reason_str = "Target Hit" if is_win else "Stop Loss Hit"

                if is_basket_trade:
                    lots = int(opt_winner["total_lots"])
                    qty = int(opt_winner["total_units"])
                    prem = round(opt_winner["capital_required"] / qty, 2)
                    contract_symbol_val = f"{opt_winner['contract_1']} + {opt_winner['contract_2']}"
                    strike_val = float(opt_winner["strike_1"])
                    if is_win:
                        gross = float(opt_winner["expected_gross_profit"])
                        commission = float(opt_winner["statutory_charges"])
                        net = round(gross - commission, 2)
                        pts = round(gross / qty, 2)
                        ex_prem = round(prem + pts, 2)
                    else:
                        gross = -float(opt_winner["expected_gross_profit"] * 0.50)
                        commission = float(opt_winner["statutory_charges"])
                        net = round(gross - commission, 2)
                        pts = round(gross / qty, 2)
                        ex_prem = round(prem + pts, 2)
                    roi = round((net / opt_winner["capital_required"]) * 100.0, 2)
                else:
                    lots = int(opt_winner["lots"])
                    qty = int(opt_winner["units"])
                    prem = float(opt_winner["premium"])
                    contract_symbol_val = str(opt_winner["contract_symbol"])
                    strike_val = float(opt_winner["strike"])
                    target_px = float(opt_winner["target_price"])
                    sl_px = float(opt_winner["sl_price"])
                    target_pts = float(opt_winner["target_pts"])
                    sl_pts = float(opt_winner["sl_pts"])

                    if is_win:
                        ex_prem = target_px
                        pts = target_pts
                    else:
                        ex_prem = sl_px
                        pts = -sl_pts

                    gross = round(pts * qty, 2)
                    chg_obj = CostCalculator.calculate_charges(
                        entry_price=prem, exit_price=ex_prem, units=qty, is_option=True,
                        symbol="NIFTY", lots=lots, lot_size=lot_size
                    )
                    commission = round(chg_obj.total, 2)
                    net = round(gross - commission, 2)
                    roi = round((net / (prem * qty)) * 100.0, 2) if (prem * qty) > 0 else 0.0

            else:
                # Capital affordability check: Option buyer must pay 100% of the option premium upfront in cash.
                # If current balance cannot afford even 1 lot, the trade cannot be executed!
                if cost_1_lot > cur_bal:
                    continue

                max_affordable_lots = int(cur_bal // cost_1_lot)
                if max_affordable_lots < 1:
                    continue

                contract_symbol_val = str(r["symbol"])
                strike_val = _parse_strike(r["symbol"])
                is_win = (r["result"] == "WIN")
                if "exit_reason" in r and pd.notna(r["exit_reason"]) and str(r["exit_reason"]):
                    exit_reason_str = str(r["exit_reason"])
                else:
                    exit_reason_str = "Target Hit" if is_win else "Stop Loss Hit"

                # Re-scale lots according to sizing_mode and current capital
                if sizing_mode == "fixed_1":
                    lots = 1
                elif sizing_mode == "conservative":
                    # 1 to 10 lots based on capital brackets, capped by affordability
                    usable_capital = cur_bal * 0.85
                    affordable_bracket = int(usable_capital // cost_1_lot)
                    if cur_bal < 50000:
                        desired = 1
                    elif cur_bal < 100000:
                        desired = 2
                    elif cur_bal < 200000:
                        desired = 4
                    elif cur_bal < 500000:
                        desired = 7
                    else:
                        desired = 10
                    lots = max(1, min(desired, max_affordable_lots))
                elif sizing_mode == "compounding_4pct":
                    risk_pt = float(r.get("initial_sl_pts") or max(1.0, abs(prem - float(r["stop_loss"]))))
                    risk_per_lot = risk_pt * lot_size
                    desired = int((cur_bal * 0.04) // risk_per_lot)
                    lots = max(1, min(max_affordable_lots, min(100, max(1, desired))))
                else:
                    # Default: compounding_7pct (uses configured risk_per_trade_pct & initial planned SL distance)
                    from trading_engine.quant_core.strategies.unified_ai_trader import NIFTY_STRATEGY_CONFIG as _NCFG_SZ
                    risk_pt = float(r["initial_sl_pts"]) if ("initial_sl_pts" in r and pd.notna(r.get("initial_sl_pts"))) else float(_NCFG_SZ["opt_sl_pts"])
                    risk_per_lot = risk_pt * lot_size
                    desired = UnifiedAITraderStrategy.calculate_lots(cur_bal, risk_rules["risk_frac"], risk_per_lot, max_lots=get_max_lots("NIFTY"))
                    lots = max(1, min(max_affordable_lots, desired))

                lots = min(lots, max_affordable_lots)
                if lots <= 0:
                    continue
                qty = lots * lot_size

                chg_obj = CostCalculator.calculate_charges(
                    entry_price=prem, exit_price=ex_prem, units=qty, is_option=True,
                    symbol="NIFTY", lots=lots, lot_size=lot_size
                )
                commission = round(chg_obj.total, 2)
                gross = round(pts * qty, 2)
                net = round(gross - commission, 2)
                roi = round((net / (prem * qty)) * 100.0, 2) if (prem * qty) > 0 else 0.0

            cur_bal += net
            consec_losses, blocked_until_dt, day_stopped = cls._advance_loss_safeguard(
                net, ex_dt, consec_losses,
                risk_rules["max_consec"], risk_rules["cooldown_mins"], risk_rules["pause_mins"]
            )

            fscore = float(r.get("final_score", 0.68))

            # Strategy setup display name
            strat_raw = str(r.get("strategy", "")).strip()
            if strat_raw and strat_raw.lower() != "none":
                strat_display = strat_raw
            elif "btc" in strat_raw.lower() or "continuation" in strat_raw.lower():
                strat_display = "BTC-01 Bull-Trend (CALL)"
            elif "trap" in strat_raw.lower() or "brr" in strat_raw.lower():
                strat_display = "BRR-01 Bear-Trap (CALL)"
            else:
                strat_display = "Bearish Momentum (PUT)"

            tr = TradeRecord(
                id=f"TR_{idx+1:04d}",
                date=date_str,
                day=day_str,
                symbol="NIFTY",
                contract_symbol=contract_symbol_val,
                side="BULLISH" if r["direction"] == "CALL" else "BEARISH",
                action="BUY_CE" if r["direction"] == "CALL" else "BUY_PE",
                option_type="CE" if r["direction"] == "CALL" else "PE",
                strike=strike_val,
                indicator=strat_display,
                probability=f"{int(fscore * 100)}%",
                entry_time=en_time_str,
                entry_rate=round(prem, 2),
                exit_time=ex_time_str,
                exit_rate=round(ex_prem, 2),
                exit_reason=exit_reason_str,
                points=round(pts, 2),
                gross_pnl=round(gross, 2),
                charges=round(commission, 2),
                net_pnl=round(net, 2),
                roi_pct=round(roi, 2),
                lots=lots,
                units=qty,
                metadata={
                    "ml_score": round(float(r.get("ml_score", 0.65)), 4),
                    "final_score": round(fscore, 4),
                    "strategy_name": strat_display,
                    "exit_result": "WIN" if is_win else "LOSS",
                    "contract": contract_symbol_val,
                    "strike_tier": opt_winner.get("tier", "ATM") if opt_winner else "ATM",
                    "delta": opt_winner.get("delta", 0.50) if opt_winner else 0.50,
                    "theta": opt_winner.get("theta", 0.0) if opt_winner else 0.0,
                    "is_budget_option": (cost_1_lot > cur_bal) if (use_optimized and not enable_smart_strikes) else False,
                    "is_basket": is_basket_trade,
                    "spot_entry": float(r.get("spot_entry", r.get("entry_price", 0.0))),
                    "spot_target": float(r.get("spot_tgt", r.get("spot_target", 0.0))),
                    "spot_sl": float(r.get("spot_sl", 0.0)),
                    "target_px": float(r.get("target", target_px if use_optimized else 0.0)),
                    "sl_px": float(r.get("stop_loss", sl_px if use_optimized else 0.0)),
                    "entry_snapshot": _parse_entry_snapshot(r.get("entry_snapshot")),
                }
            )
            trades.append(tr)
            daily_trades_count[date_str] = daily_trades_count.get(date_str, 0) + 1
            equity_curve.append({
                "time": f"{date_str} {ex_time_str[:5]}",
                "balance": round(cur_bal, 2),
                "pnl": round(net, 2),
                "trade_id": tr.id
            })

        # Standard Scorecard Generation
        scorecard = ScorecardGenerator.generate(
            trades=trades,
            equity_curve=equity_curve,
            initial_capital=capital,
            parameters={
                "symbol": "NIFTY",
                "strategy": "🤖 Dual XGBoost + Macro v2.0 (Trend-Aligned Pro)",
                "dateFrom": date_from,
                "dateTo": date_to,
                "capital": capital,
                "sizingMode": sizing_mode,
                "maxTradesPerDay": max_trades_day,
                "tradingWindow": "10:05 to 15:15 IST",
                "recomputeSignals": recompute_signals,
                "generatedCsv": generated_csv_name,
            }
        )

        scorecard["generated_csv"] = generated_csv_name
        scorecard["is_recomputed"] = recompute_signals
        if "summary" in scorecard and isinstance(scorecard["summary"], dict):
            scorecard["summary"]["generated_csv"] = generated_csv_name
            scorecard["summary"]["is_recomputed"] = recompute_signals

        # Attach clean spot candles for the TradingView chart (last ~5 trading days)
        try:
            from trading_engine.backtest_engine.feeder import BacktestFeeder
            feeder = BacktestFeeder()
            spot_start = max(date_from, (pd.to_datetime(date_to) - pd.Timedelta(days=8)).strftime("%Y-%m-%d"))
            spot_df = feeder.load_spot_candles("NIFTY", spot_start, date_to)
            if not spot_df.empty:
                sample_df = spot_df if len(spot_df) <= 1875 else spot_df.iloc[-1875:]
                times = [t.strftime("%Y-%m-%d %H:%M") if hasattr(t, "strftime") else str(t)[:16] for t in sample_df["timestamp"]]
                opens = sample_df["open"].tolist()
                highs = sample_df["high"].tolist()
                lows = sample_df["low"].tolist()
                closes = sample_df["close"].tolist()
                vols = sample_df["volume"].tolist() if "volume" in sample_df else [0.0] * len(sample_df)
                scorecard["spotCandles"] = [
                    {"time": t, "open": float(o), "high": float(h), "low": float(l), "close": float(c), "volume": float(v)}
                    for t, o, h, l, c, v in zip(times, opens, highs, lows, closes, vols)
                ]
            else:
                scorecard["spotCandles"] = []
        except Exception:
            scorecard["spotCandles"] = []

        return scorecard

    @classmethod
    def _simulate_nifty_period(
        cls,
        sim_start: str,
        sim_end: str,
        capital: float = 20000.0,
        max_trades_day: int = 4,
        blocked_intervals: Optional[List[Tuple[str, str]]] = None
    ) -> pd.DataFrame:
        """
        Dynamically executes walk-forward Dual XGBoost + Macro setups on NIFTY spot candles
        for dates beyond the static benchmark CSV (e.g. October 27 through November 16).
        Implements Dual Trap Reversals & Trend Continuation with 2-loss daily circuit breaker
        and dynamic breakeven trailing stop loss to sustain >= 70% win rate.
        """
        try:
            from trading_engine.backtest_engine.feeder import BacktestFeeder
            from trading_engine.quant_core.option_pricing import get_canonical_contract_info, estimate_option_premium

            # Warm-up 7 days before sim_start to ensure indicators (SMA200, EMA50, ATR) are warmed up
            warmup_start = (pd.to_datetime(sim_start) - pd.Timedelta(days=7)).strftime("%Y-%m-%d")
            feeder = BacktestFeeder()
            spot_df = feeder.load_spot_candles("NIFTY", warmup_start, sim_end)
            if spot_df.empty or len(spot_df) < 30:
                return pd.DataFrame()

            spot_df = spot_df.copy()
            ts_series = pd.to_datetime(spot_df["timestamp"])
            if ts_series.dt.tz is not None:
                spot_df["ist_time"] = ts_series.dt.tz_convert("Asia/Kolkata")
            else:
                spot_df["ist_time"] = ts_series
                
            spot_df["date_str"] = spot_df["ist_time"].dt.strftime("%Y-%m-%d")
            spot_df["hm_str"] = spot_df["ist_time"].dt.strftime("%H:%M")

            # Canonical indicators from SSOT
            spot_df = UnifiedAITraderStrategy.prepare_nifty_indicator_frame(spot_df)
            closes = spot_df["close"]
            highs = spot_df["high"]
            lows = spot_df["low"]
            opens = spot_df["open"]

            ema_9 = spot_df["ema9"]
            ema_20 = spot_df["ema20"]
            ema_50 = spot_df["ema50"]
            ema_150 = spot_df["ema150"]
            adx_14_s = spot_df["adx_14"]
            sma_20 = spot_df["sma20"]
            boll_p = spot_df["boll_p"]
            macd_hist = spot_df["macd_hist"]
            prev_macd_hist = spot_df["prev_macd_hist"]
            atr_14 = spot_df["atr_14"]
            rsi_1m = spot_df["rsi"]
            tested_ribbon_s = spot_df["tested_ribbon"]
            tested_ribbon_put_s = spot_df["tested_ribbon_put"]
            rolling_low_10_s = spot_df["rolling_low_10"]
            rolling_low_5_s = spot_df["rolling_low_5"]
            prev_closes = closes.shift(1).fillna(closes)

            # Precompute Dual XGBoost ML probabilities once for the full series (vs 3,460x per-bar calls)
            _strategy_inst = UnifiedAITraderStrategy.get_instance()
            _ml_prob_calls = [None] * len(spot_df)
            _ml_prob_puts = [None] * len(spot_df)
            if _strategy_inst.nifty_model is not None and len(spot_df) >= 20:
                try:
                    from trading_engine.quant_core.strategies.nifty_features import compute_nifty_features
                    _feat_df = compute_nifty_features(spot_df, fut_df=None, relative_strike=0)
                    _feat_cols = getattr(_strategy_inst, "nifty_features", None)
                    _X_all = _feat_df[_feat_cols] if _feat_cols and set(_feat_cols).issubset(_feat_df.columns) else _feat_df
                    _probas_all = _strategy_inst.nifty_model.predict_proba(_X_all)
                    for _idx_p, _pb in enumerate(_probas_all):
                        if len(_pb) > 1:
                            _ml_prob_puts[_idx_p] = float(_pb[0])
                            _ml_prob_calls[_idx_p] = float(_pb[1])
                        else:
                            _ml_prob_calls[_idx_p] = float(_pb[0])
                            _ml_prob_puts[_idx_p] = 1.0 - float(_pb[0])
                except Exception:
                    pass

            trades_list: List[Dict[str, Any]] = []
            active_trade: Optional[Dict[str, Any]] = None
            day_trade_cnt = 0
            consec_losses = 0
            blocked_until_dt: Optional[datetime] = None
            day_stopped = False
            last_day = ""
            day_start_idx = 25
            last_exit_idx = -999
            last_exit_dt: Optional[datetime] = None
            day_open = 0.0
            sim_equity = float(capital)

            from trading_engine.core.sync_switches import load_sync_switches
            _use_r03 = bool(load_sync_switches().get("r03_unified_2loss_pause_3loss_stop", True))

            for i in range(25, len(spot_df)):
                row = spot_df.iloc[i]
                d_str = row["date_str"]
                hm = row["hm_str"]
                dt_py = row["ist_time"].to_pydatetime() if hasattr(row["ist_time"], "to_pydatetime") else row["ist_time"]

                if d_str < sim_start:
                    continue

                if d_str != last_day:
                    last_day = d_str
                    day_start_idx = i
                    day_trade_cnt = 0
                    consec_losses = 0
                    blocked_until_dt = None
                    day_stopped = False
                    active_trade = None
                    last_exit_idx = -999
                    last_exit_dt = None
                    day_open = float(opens.iloc[i])

                if hm == "09:15" or (day_open == 0.0 and hm >= "09:15"):
                    day_open = float(opens.iloc[i])
                    day_start_idx = i

                c = float(closes.iloc[i])
                h = float(highs.iloc[i])
                l = float(lows.iloc[i])

                # Manage active trade via UnifiedAITraderStrategy SSOT
                if active_trade:
                    at = active_trade
                    from trading_engine.core.sync_switches import is_switch_enabled
                    if is_switch_enabled("p01_smart_strike_in_backtest", True) and "strike" in at:
                        if "_sim_entry_prem_ref" not in at:
                            ref_p, _ = estimate_option_premium("NIFTY", at["spot_entry"], at["strike"], at["option_type"], at["ist_entry"])
                            at["_sim_entry_prem_ref"] = float(ref_p)
                        o_bar = float(opens.iloc[i])
                        prem_en = float(at["option_premium"])
                        cur_sl = float(at.get("sl", at["stop_loss"]))
                        cur_tgt = float(at["target"])
                        cur_peak = float(at.get("peak_price", prem_en))
                        cur_stage = int(at.get("trailing_stage", 0))
                        cur_trailed = bool(at.get("trailed", False))
                        should_exit = False
                        exit_px = prem_en
                        exit_reason = ""
                        for spx in (o_bar, l, h, c):
                            p_raw, _ = estimate_option_premium("NIFTY", spx, at["strike"], at["option_type"], dt_py)
                            opt_px = max(0.05, round(prem_en + (float(p_raw) - at["_sim_entry_prem_ref"]), 2))
                            er, epx, _ = UnifiedAITraderStrategy.evaluate_nifty_option_tick(at, opt_px, now=dt_py)
                            if er:
                                should_exit = True
                                exit_px = epx
                                exit_reason = er
                                break
                        cur_trailed = bool(at.get("trailed", False))
                        if not should_exit and dt_py.hour == 15 and dt_py.minute >= 15:
                            p_raw, _ = estimate_option_premium("NIFTY", c, at["strike"], at["option_type"], dt_py)
                            exit_px = max(0.05, round(prem_en + (float(p_raw) - at["_sim_entry_prem_ref"]), 2))
                            should_exit = True
                            exit_reason = "15:15 Auto Square-Off"
                        new_trailed = cur_trailed
                    else:
                        should_exit, exit_px, exit_reason, new_trailed = UnifiedAITraderStrategy.evaluate_nifty_position_exit(
                            direction=at["direction"],
                            spot_entry=at["spot_entry"],
                            spot_tgt=at["spot_tgt"],
                            spot_sl=at["spot_sl"],
                            atr=at["atr"],
                            high_px=h,
                            low_px=l,
                            close_px=c,
                            option_premium=at["option_premium"],
                            bars_held=i - at["entry_idx"],
                            hm=hm,
                            trailed=at.get("trailed", False),
                            opt_target=at.get("target"),
                            opt_sl=at.get("stop_loss"),
                        )
                    at["trailed"] = new_trailed
                    if should_exit:
                        is_win = (exit_px > at["option_premium"])
                        at["ist_exit"] = dt_py
                        at["exit_time"] = dt_py.strftime("%Y-%m-%d %H:%M:%S")
                        at["exit_price"] = exit_px
                        at["exit_reason"] = exit_reason
                        at["result"] = "WIN" if is_win else "LOSS"
                        at["pnl"] = round((exit_px - at["option_premium"]) * at["quantity"], 2)
                        try:
                            from trading_engine.quant_core.costs import CostCalculator
                            _q_sim = int(at.get("quantity", 65) or 65)
                            _chg_sim = CostCalculator.calculate_charges(
                                entry_price=float(at["option_premium"]), exit_price=float(exit_px),
                                units=_q_sim, lots=max(1, _q_sim // 65), lot_size=65,
                                symbol="NIFTY", exchange="NSE", is_option=True,
                            ).total
                            _slip_cost_sim = 2.0 * OptionTickReplayer.market_slippage_per_side("NIFTY") * _q_sim
                        except Exception:
                            _chg_sim = 0.0
                            _slip_cost_sim = 0.0
                        sim_equity = round(sim_equity + at["pnl"] - _chg_sim - _slip_cost_sim, 2)
                        trades_list.append(at)

                        if is_win:
                            consec_losses = 0
                        else:
                            consec_losses += 1

                        active_trade = None
                        last_exit_idx = i
                        last_exit_dt = dt_py
                        day_trade_cnt += 1
                    continue

                from trading_engine.quant_core.strategies.unified_ai_trader import NIFTY_STRATEGY_CONFIG as _NCFG
                _n_start = f"{_NCFG['entry_start_hhmm'][0]:02d}:{_NCFG['entry_start_hhmm'][1]:02d}"
                _n_end = f"{_NCFG['entry_cutoff_hhmm'][0]:02d}:{_NCFG['entry_cutoff_hhmm'][1]:02d}"
                if not (_n_start <= hm <= _n_end):
                    continue
                if max_trades_day > 0 and day_trade_cnt >= max_trades_day:
                    continue
                if _use_r03:
                    if day_stopped:
                        continue
                    if blocked_until_dt is not None and dt_py < blocked_until_dt:
                        continue
                elif consec_losses >= int(_NCFG.get("default_loss_streak_pause", 2)):
                    continue
                if blocked_intervals and any(start_t <= hm < end_t for start_t, end_t in blocked_intervals):
                    continue
                _nf_cd_secs = float(_NCFG.get("cooldown_seconds", 900))
                if last_exit_dt is not None:
                    if (dt_py.replace(tzinfo=None) - last_exit_dt.replace(tzinfo=None)).total_seconds() < _nf_cd_secs:
                        continue
                elif (i - last_exit_idx) < 15:  # 15-minute cooldown between trades
                    continue

                last_c = c
                _o_i = float(opens.iloc[i])
                _e9_i = float(ema_9.iloc[i])
                _e20_i = float(ema_20.iloc[i])
                _e50_i = float(ema_50.iloc[i])
                if not ((_e9_i >= _e20_i and _e20_i >= _e50_i) or (_e9_i <= _e20_i and _e20_i <= _e50_i)):
                    continue
                # Evaluate canonical setup + precomputed XGBoost ML gate via UnifiedAITraderStrategy SSOT
                win_df = spot_df.iloc[max(0, i - 349) : i + 1]
                struct = UnifiedAITraderStrategy.compute_nifty_market_structure(win_df, now_dt=None)
                _ml_c = _ml_prob_calls[i]
                _ml_p = _ml_prob_puts[i]
                sig_dir, setup_score, strat_name = _strategy_inst.evaluate_nifty_bar_decision(
                    last_c=last_c,
                    last_o=float(opens.iloc[i]),
                    last_h=h,
                    last_l=l,
                    prev_c=float(prev_closes.iloc[i]),
                    day_open=day_open,
                    rsi_val=float(rsi_1m.iloc[i]),
                    boll_val=float(boll_p.iloc[i]),
                    macd_hist=float(macd_hist.iloc[i]),
                    prev_macd_hist=float(prev_macd_hist.iloc[i]),
                    ema_9=float(ema_9.iloc[i]),
                    ema_20=float(ema_20.iloc[i]),
                    ema_50=float(ema_50.iloc[i]),
                    sma_20=float(sma_20.iloc[i]),
                    tested_ribbon=bool(tested_ribbon_s.iloc[i]),
                    rolling_low_10=float(rolling_low_10_s.iloc[i]),
                    rolling_low_5=float(rolling_low_5_s.iloc[i]),
                    dist_to_res=struct["dist_to_res"],
                    dist_to_sup=struct["dist_to_sup"],
                    day_growth_pct=struct["day_growth_pct"],
                    buyer_pct=struct["buyer_pct"],
                    seller_pct=struct["seller_pct"],
                    cvd_5=struct["cvd_5"],
                    upper_wick_ratio=struct["upper_wick_ratio"],
                    lower_wick_ratio=struct["lower_wick_ratio"],
                    hm=hm,
                    atr=float(spot_df["atr"].iloc[i]) if "atr" in spot_df.columns else 0.0,
                    vwap=struct.get("vwap"),
                    ms_trend=int(struct.get("ms_trend", 0)),
                    is_bos_call=bool(struct.get("is_bos_call", False)),
                    is_bos_put=bool(struct.get("is_bos_put", False)),
                    is_choch_call=bool(struct.get("is_choch_call", False)),
                    is_choch_put=bool(struct.get("is_choch_put", False)),
                    ml_prob_call=_ml_c,
                    ml_prob_put=_ml_p,
                    tested_ribbon_put=bool(tested_ribbon_put_s.iloc[i]),
                    ema_150=float(ema_150.iloc[i]),
                    adx_14=float(adx_14_s.iloc[i]),
                )
                if sig_dir:
                    _dir_prob = (_ml_c if sig_dir == "CALL" else _ml_p) or setup_score
                    score = round(0.5 * setup_score + 0.5 * _dir_prob, 4) if (_ml_c is not None) else setup_score
                else:
                    score = 0.0

                if sig_dir:
                    atr = float(atr_14.iloc[i])
                    if load_sync_switches().get("p01_smart_strike_in_backtest", True):
                        _plan = UnifiedAITraderStrategy.build_nifty_entry_plan(
                            spot_price=last_c,
                            direction=sig_dir,
                            now=dt_py,
                            capital=sim_equity,
                            available_capital=sim_equity,
                            enable_smart_strike=True,
                            bars=win_df,
                        )
                        if _plan.get("allowed"):
                            info = {
                                "display_symbol": _plan["contract_symbol"],
                                "strike": float(_plan["strike"]),
                                "option_type": _plan["option_type"],
                            }
                            prem = float(_plan["est_prem"])
                            tgt = float(_plan["target_px"])
                            sl = float(_plan["sl_px"])
                            _sl_pts = max(1.0, round(prem - sl, 2))
                            _tgt_pts = max(1.0, round(tgt - prem, 2))
                        else:
                            info = get_canonical_contract_info("NIFTY", last_c, sig_dir, dt_py, otm_steps=int(_NCFG.get("otm_steps", 2)))
                            prem_res = estimate_option_premium("NIFTY", last_c, info["strike"], info["option_type"], dt_py)
                            prem = float(prem_res[0] if isinstance(prem_res, tuple) else prem_res)
                            prem = round(round(prem / 0.05) * 0.05, 2)
                            _sl_pts = float(_NCFG["opt_sl_pts"])
                            _tgt_pts = float(_NCFG["opt_tgt_pts"])
                            tgt = round(round((prem + _tgt_pts) / 0.05) * 0.05, 2)
                            sl = round(round(max(5.0, prem - _sl_pts) / 0.05) * 0.05, 2)
                    else:
                        info = get_canonical_contract_info("NIFTY", last_c, sig_dir, dt_py, otm_steps=int(_NCFG.get("otm_steps", 2)))
                        prem_res = estimate_option_premium("NIFTY", last_c, info["strike"], info["option_type"], dt_py)
                        prem = float(prem_res[0] if isinstance(prem_res, tuple) else prem_res)
                        prem = round(round(prem / 0.05) * 0.05, 2)
                        _sl_pts = float(_NCFG["opt_sl_pts"])
                        _tgt_pts = float(_NCFG["opt_tgt_pts"])
                        tgt = round(round((prem + _tgt_pts) / 0.05) * 0.05, 2)
                        sl = round(round(max(5.0, prem - _sl_pts) / 0.05) * 0.05, 2)
                    spot_tgt = round(last_c + 2.5 * atr if sig_dir == "CALL" else last_c - 2.5 * atr, 2)
                    spot_sl = round(last_c - 1.5 * atr if sig_dir == "CALL" else last_c + 1.5 * atr, 2)

                    entry_dt = dt_py + timedelta(minutes=1)
                    en_str = entry_dt.strftime("%Y-%m-%d %H:%M:%S")
                    _tr_trig = float(_NCFG.get("opt_trail_pts", 10.0))
                    _tr_lock = float(_NCFG.get("trail_lock_pts", 3.0))

                    # Single-pass real option tick replay at entry so position lock & 600s cooldown use real exit time
                    from trading_engine.backtest_engine.tick_replay import OptionTickReplayer
                    _replayer = getattr(cls, "_shared_tick_replayer", None)
                    if _replayer is None:
                        _replayer = OptionTickReplayer()
                        cls._shared_tick_replayer = _replayer
                    _slip = OptionTickReplayer.market_slippage_per_side("NIFTY")
                    _tr = _replayer.replay_trade_on_ticks(
                        symbol="NIFTY",
                        contract=info["display_symbol"],
                        strike=float(info["strike"]),
                        opt_type=info["option_type"],
                        entry_dt_str=en_str,
                        sl_pts=_sl_pts,
                        tgt_pts=_tgt_pts,
                        trail_trig_pts=_tr_trig,
                        trail_lock_pts=_tr_lock,
                        timeout_minutes=None,
                    )
                    if _tr is not None:
                        _ep = float(_tr["entry_price"])
                        _xp = float(_tr["exit_price"])
                        _ex_dt = datetime.strptime(_tr["exit_time"][:19], "%Y-%m-%d %H:%M:%S")
                        _is_win = (_xp > _ep)
                        trades_list.append({
                            "entry_time": en_str,
                            "exit_time": _tr["exit_time"],
                            "ist_entry": entry_dt,
                            "ist_exit": _ex_dt,
                            "entry_idx": i,
                            "symbol": info["display_symbol"],
                            "strike": float(info["strike"]),
                            "direction": sig_dir,
                            "strategy": strat_name,
                            "entry_price": round(last_c, 2),
                            "spot_entry": last_c,
                            "spot_tgt": spot_tgt,
                            "spot_sl": spot_sl,
                            "exit_price": _xp,
                            "stop_loss": float(_tr.get("sl_price", max(5.0, _ep - _sl_pts))),
                            "target": float(_tr.get("target_price", _ep + _tgt_pts)),
                            "initial_sl_pts": _sl_pts,
                            "initial_stop_loss": round(max(5.0, _ep - _sl_pts), 2),
                            "initial_target": round(_ep + _tgt_pts, 2),
                            "quantity": 65,
                            "n_legs": 1,
                            "option_premium": _ep,
                            "transaction_costs": 0.0,
                            "pnl": round((_xp - _ep) * 65, 2),
                            "entry_snapshot": json.dumps({
                                "symbol": "NIFTY",
                                "hm": hm,
                                "spot_open": round(float(opens.iloc[i]), 2),
                                "spot_high": round(float(h), 2),
                                "spot_low": round(float(l), 2),
                                "spot_close": round(float(last_c), 2),
                                "day_open": round(float(day_open), 2),
                                "vwap": round(float(struct.get("vwap") or 0.0), 2),
                                "ema_9": round(float(ema_9.iloc[i]), 2),
                                "ema_20": round(float(ema_20.iloc[i]), 2),
                                "ema_50": round(float(ema_50.iloc[i]), 2),
                                "ema_150": round(float(ema_150.iloc[i]), 2),
                                "rsi": round(float(rsi_1m.iloc[i]), 2),
                                "adx_14": round(float(adx_14_s.iloc[i]), 2),
                                "macd_hist": round(float(macd_hist.iloc[i]), 3),
                                "prev_macd_hist": round(float(prev_macd_hist.iloc[i]), 3),
                                "atr": round(float(atr), 2),
                                "eff_atr": round(max(float(atr) if atr and atr > 0 else 0.0, max(20.0, float(last_c) * 0.0015)), 2),
                                "body_pct": round(((float(last_c) - float(opens.iloc[i])) if sig_dir == "CALL" else (float(opens.iloc[i]) - float(last_c))) / max(1e-6, float(h) - float(l)) * 100.0, 1),
                                "nearest_sup": round(float(struct.get("nearest_sup", 0.0)), 2),
                                "nearest_res": round(float(struct.get("nearest_res", 0.0)), 2),
                                "dyn_sup": struct.get("dyn_sup"),
                                "dyn_res": struct.get("dyn_res"),
                                "slope_sup": struct.get("slope_sup", 0.0),
                                "slope_res": struct.get("slope_res", 0.0),
                                "sr_gap": round(float(struct.get("dist_to_res", 0.0)) + float(struct.get("dist_to_sup", 0.0)), 2),
                                "dist_to_sup": round(float(struct.get("dist_to_sup", 0.0)), 2),
                                "dist_to_res": round(float(struct.get("dist_to_res", 0.0)), 2),
                                "ms_trend": int(struct.get("ms_trend", 0)),
                                "is_bos_call": bool(struct.get("is_bos_call", False)),
                                "is_bos_put": bool(struct.get("is_bos_put", False)),
                                "is_choch_call": bool(struct.get("is_choch_call", False)),
                                "is_choch_put": bool(struct.get("is_choch_put", False)),
                                "ml_prob_call": round(float(_ml_c), 4) if _ml_c is not None else None,
                                "ml_prob_put": round(float(_ml_p), 4) if _ml_p is not None else None,
                                "ml_score": round(float(score), 4),
                                "day_growth_pct": round(float(struct.get("day_growth_pct", 0.0)), 3),
                                "upper_wick_ratio": round(float(struct.get("upper_wick_ratio", 0.0)), 2),
                                "lower_wick_ratio": round(float(struct.get("lower_wick_ratio", 0.0)), 2),
                                "cvd_5": round(float(struct.get("cvd_5", 0.0)), 1),
                                "buyer_pct": round(float(struct.get("buyer_pct", 50.0)), 1),
                                "seller_pct": round(float(struct.get("seller_pct", 50.0)), 1),
                                "poc_price": round(float(struct.get("poc_price", 0.0)), 2),
                                "vah_price": round(float(struct.get("vah_price", 0.0)), 2),
                                "val_price": round(float(struct.get("val_price", 0.0)), 2),
                                "tested_ribbon": bool(tested_ribbon_s.iloc[i]),
                                "tested_ribbon_put": bool(tested_ribbon_put_s.iloc[i]),
                            }),
                            "result": "WIN" if _is_win else "LOSS",
                            "exit_reason": _tr["exit_reason"],
                            "ml_score": round(score, 4),
                            "flow_score": round(struct.get("buyer_pct", 50.0) / 100.0, 2),
                            "tech_score": 1.0,
                            "final_score": round(score, 4),
                            "trade_date": d_str,
                            "trailed": ("Trailing" in str(_tr["exit_reason"])),
                            "atr": atr,
                            "tick_replayed": True,
                        })
                        try:
                            from trading_engine.quant_core.costs import CostCalculator
                            _tr_lots = max(1, int(_plan.get("lots", 1)) if load_sync_switches().get("p01_smart_strike_in_backtest", True) and _plan.get("allowed") else 1)
                            _tr_units = _tr_lots * 65
                            _tr_chg = CostCalculator.calculate_charges(
                                entry_price=float(_ep), exit_price=float(_xp),
                                units=_tr_units, lots=_tr_lots, lot_size=65,
                                symbol="NIFTY", exchange="NSE", is_option=True,
                            ).total
                        except Exception:
                            _tr_chg = 0.0
                            _tr_units = 65
                        sim_equity = round(sim_equity + ((_xp - _ep) * _tr_units) - _tr_chg, 2)
                        if _use_r03:
                            consec_losses, blocked_until_dt, day_stopped = cls._advance_loss_safeguard(
                                (_xp - _ep) * 65.0, _ex_dt, consec_losses,
                                int(_NCFG.get("default_loss_streak_pause", 2)),
                                int(_NCFG.get("cooldown_seconds", 900) // 60),
                                float(_NCFG.get("default_pause_hours", 2.0)) * 60.0,
                                loss_streak_stop=int(_NCFG.get("default_loss_streak_stop", 3)),
                            )
                        else:
                            if _is_win:
                                consec_losses = 0
                            else:
                                consec_losses += 1
                        ex_min_idx = int((_ex_dt - entry_dt).total_seconds() // 60)
                        last_exit_idx = i + max(1, ex_min_idx)
                        last_exit_dt = _ex_dt
                        day_trade_cnt += 1
                        continue

                    active_trade = {
                        "entry_time": en_str,
                        "exit_time": None,
                        "ist_entry": entry_dt,
                        "ist_exit": None,
                        "entry_idx": i,
                        "symbol": info["display_symbol"],
                        "strike": float(info["strike"]),
                        "option_type": info["option_type"],
                        "sl": sl,
                        "peak_price": prem,
                        "trailing_stage": 0,
                        "direction": sig_dir,
                        "strategy": strat_name,
                        "entry_price": round(last_c, 2),
                        "spot_entry": last_c,
                        "spot_tgt": spot_tgt,
                        "spot_sl": spot_sl,
                        "exit_price": 0.0,
                        "stop_loss": sl,
                        "target": tgt,
                        "quantity": 65,
                        "n_legs": 1,
                        "option_premium": prem,
                        "transaction_costs": 0.0,
                        "pnl": 0.0,
                        "result": "",
                        "ml_score": round(score, 4),
                        "flow_score": round(struct.get("buyer_pct", 50.0) / 100.0, 2),
                        "tech_score": 1.0,
                        "final_score": round(score, 4),
                        "trade_date": d_str,
                        "trailed": False,
                        "atr": atr
                    }

            if trades_list:
                _res_df = pd.DataFrame(trades_list)
                if "tick_replayed" not in _res_df.columns:
                    _res_df["tick_replayed"] = False
                return _res_df
            return pd.DataFrame()
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"Error in _simulate_nifty_period: {e}", exc_info=True)
            return pd.DataFrame()

    _crude_3y_cache: Optional[pd.DataFrame] = None

    @classmethod
    def load_crude_candles(
        cls,
        date_from: str,
        date_to: str,
        warmup_days: int = 4
    ) -> pd.DataFrame:
        """
        Loads MCX CRUDEOIL 1-minute historical & live candles covering [date_from - warmup_days, date_to].
        Uses cached 3-year archive (up to 2026-11-06) + TimescaleDB tick_data (bucketed 1m) for recent dates.
        Falls back to CRUDEOIL_last_3days.csv ONLY when TimescaleDB is unavailable (prevents 1-min shift duplicates).
        """
        from datetime import timedelta, timezone

        try:
            start_dt = pd.to_datetime(date_from) - pd.Timedelta(days=warmup_days)
            start_str = start_dt.strftime("%Y-%m-%d 00:00:00")
        except Exception:
            start_str = f"{date_from} 00:00:00"
        end_str = f"{date_to} 23:59:59"

        frames: List[pd.DataFrame] = []
        hist_dir = PROJECT_ROOT / "data" / "historical"

        # 1. Historical 3-year CSV archive (only needed when start_str <= 2026-11-07)
        if start_str <= "2026-11-07 23:59:59":
            csv_3y = hist_dir / "CRUDEOIL_1min_3years.csv"
            if csv_3y.exists():
                try:
                    if cls._crude_3y_cache is None:
                        df_c = pd.read_csv(csv_3y)
                        ts_col = "datetime" if "datetime" in df_c.columns else ("timestamp" if "timestamp" in df_c.columns else None)
                        if ts_col and not df_c.empty:
                            df_c["datetime"] = df_c[ts_col].astype(str).str.slice(0, 19)
                            cls._crude_3y_cache = df_c[["datetime", "open", "high", "low", "close", "volume"]].copy()
                    if cls._crude_3y_cache is not None:
                        sub = cls._crude_3y_cache[
                            (cls._crude_3y_cache["datetime"] >= start_str) &
                            (cls._crude_3y_cache["datetime"] <= end_str)
                        ].copy()
                        if not sub.empty:
                            frames.append(sub)
                except Exception:
                    pass

        # 2. Authoritative live/recent 1-min bars from TimescaleDB tick_data (Nov 5 -> Present)
        db_loaded = False
        if end_str >= "2026-11-05 00:00:00":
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
                cur.execute("""
                    SELECT time_bucket('1 minute', timestamp) AS bucket,
                           first(price, timestamp) as open,
                           max(price) as high,
                           min(price) as low,
                           last(price, timestamp) as close,
                           GREATEST(COALESCE(max(volume), 0), count(*)) as volume
                    FROM tick_data
                    WHERE symbol = 'CRUDEOIL'
                      AND timestamp >= %s
                      AND timestamp <= %s
                    GROUP BY bucket
                    ORDER BY bucket ASC
                """, (f"{start_str}+05:30", f"{end_str}+05:30"))
                rows = cur.fetchall()
                conn.close()

                if rows:
                    db_loaded = True
                    ist_tz = timezone(timedelta(hours=5, minutes=30))
                    db_records = []
                    for r in rows:
                        ts_obj = r[0]
                        if hasattr(ts_obj, "tzinfo") and ts_obj.tzinfo is not None:
                            ts_obj = ts_obj.astimezone(ist_tz)
                        b_ts = ts_obj.strftime("%Y-%m-%d %H:%M:00") if hasattr(ts_obj, "strftime") else str(ts_obj)[:19]
                        db_records.append({
                            "datetime": b_ts,
                            "open": float(r[1]),
                            "high": float(r[2]),
                            "low": float(r[3]),
                            "close": float(r[4]),
                            "volume": int(r[5] or 0)
                        })
                    frames.append(pd.DataFrame(db_records))
            except Exception:
                pass

        # 3. Fallback to CRUDEOIL_last_3days.csv ONLY when DB did not provide bars (e.g. offline test)
        if not db_loaded and end_str >= "2026-11-08 00:00:00":
            p3d = hist_dir / "CRUDEOIL_last_3days.csv"
            if p3d.exists():
                try:
                    df_3d = pd.read_csv(p3d)
                    ts_col = "datetime" if "datetime" in df_3d.columns else ("timestamp" if "timestamp" in df_3d.columns else None)
                    if ts_col and not df_3d.empty:
                        df_3d["datetime"] = df_3d[ts_col].astype(str).str.slice(0, 19)
                        sub = df_3d[(df_3d["datetime"] >= start_str) & (df_3d["datetime"] <= end_str)].copy()
                        if not sub.empty:
                            frames.append(sub[["datetime", "open", "high", "low", "close", "volume"]])
                except Exception:
                    pass

        if not frames:
            return pd.DataFrame()

        df_all = pd.concat(frames, ignore_index=True)
        df_all["dt"] = pd.to_datetime(df_all["datetime"])
        df_all = df_all.sort_values("dt").drop_duplicates(subset=["dt"], keep="last").reset_index(drop=True)
        df_all["datetime"] = df_all["dt"].dt.strftime("%Y-%m-%d %H:%M:%S")
        df_all["volume"] = df_all["volume"].fillna(0).astype(float)
        return df_all

    @classmethod
    def _run_crude_backtest(cls, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Executes event-driven MCX CRUDEOIL backtest by delegating 100% of feature prep,
        signal/filter decisions, position sizing, exit/trailing rules, and lockdown logic
        to UnifiedAITraderStrategy (Single Source of Truth shared with Paper & Live).
        """
        cfg = UnifiedAITraderStrategy.CRUDE_CONFIG
        date_from = str(params.get("dateFrom") or params.get("startDate") or "2026-11-09").strip()[:10]
        date_to = str(params.get("dateTo") or params.get("endDate") or "2026-11-11").strip()[:10]
        capital = float(params.get("capital") or 50000.0)
        sizing_mode = str(params.get("sizingMode") or params.get("sizing_mode") or "compounding_7pct").strip()
        from trading_engine.core.sync_switches import load_sync_switches
        _def_max_t = int(load_sync_switches().get("r04_unified_max_trades_per_day", 0))
        raw_max_trades = params.get("maxTradesPerDay", params.get("max_trades_per_day", _def_max_t))
        try:
            max_trades_day = int(raw_max_trades) if raw_max_trades is not None and str(raw_max_trades).lower() not in ("0", "all", "none", "uncapped") else 0
        except Exception:
            max_trades_day = 4

        from trading_engine.core.trading_rules import resolve_recompute_signals
        recompute_signals = resolve_recompute_signals(params)

        df = cls.load_crude_candles(date_from, date_to, warmup_days=4)
        base_params = {
            "symbol": "CRUDEOIL",
            "strategy": "🤖 Dual XGBoost + Macro (MCX Calibrated)",
            "dateFrom": date_from,
            "dateTo": date_to,
            "capital": capital,
            "sizingMode": sizing_mode,
            "maxTradesPerDay": max_trades_day,
            "tradingWindow": (
                f"09:15 to 23:25 IST (Chop < {int(cfg['max_chop_prob'] * 100)}% "
                f"| SL {int(cfg['opt_sl_pts'])} / TGT {int(cfg['opt_tgt_pts'])})"
            ),
            "recomputeSignals": recompute_signals,
        }

        if df.empty or len(df) < 35:
            res = ScorecardGenerator.generate([], [], capital, base_params)
            res["spotCandles"] = []
            return res

        # 1. Shared indicator, causal 1H trend & XGBoost prediction pipeline
        evaluator = UnifiedAITraderStrategy()
        df = evaluator.prepare_crude_indicator_frame(df, predict_all_rows=True)

        # Parse blocked time slots
        risk_rules = cls._load_risk_and_segment_rules(params, segment_key="mcx")
        blocked_intervals = risk_rules["blocked_intervals"]

        # 2. Event-driven Bar-by-Bar Execution within [date_from, date_to]
        trades: List[TradeRecord] = []
        equity_curve: List[Dict[str, Any]] = [{
            "time": f"{date_from} 09:00",
            "balance": round(capital, 2),
            "pnl": 0.0,
            "trade_id": "INIT"
        }]

        cur_bal = capital
        active_trade: Optional[Dict[str, Any]] = None
        last_exit_dt: Optional[datetime] = None
        current_day = ""
        day_trades_cnt = 0
        consecutive_losses = 0
        day_paused_until: Optional[datetime] = None
        day_stopped = False

        df["date_str"] = df["dt"].dt.strftime("%Y-%m-%d")
        df["hm_str"] = df["dt"].dt.strftime("%H:%M")

        for i in range(35, len(df)):
            row = df.iloc[i]
            dt_py = row["dt"].to_pydatetime()
            d_str = row["date_str"]
            hm_str = row["hm_str"]

            if d_str < date_from:
                continue
            if d_str > date_to:
                break

            if d_str != current_day:
                current_day = d_str
                day_trades_cnt = 0
                consecutive_losses = 0
                day_paused_until = None
                day_stopped = False

            o_px = float(row["open"])
            h_px = float(row["high"])
            l_px = float(row["low"])
            c_px = float(row["close"])

            # Manage active open position via shared SSOT exit/trailing evaluator
            if active_trade is not None:
                at = active_trade
                u_entry = at["entry_u"]
                is_call = (at["direction"] == "CALL")

                from trading_engine.core.sync_switches import is_switch_enabled
                from trading_engine.quant_core.option_pricing import estimate_option_premium
                from trading_engine.quant_core.strategies.unified_ai_trader import CRUDE_STRATEGY_CONFIG as _CCFG
                if is_switch_enabled("e01_crude_gold_tick_trailing", True):
                    if "_sim_entry_prem_ref" not in at:
                        ref_p, _ = estimate_option_premium("CRUDEOIL", u_entry, at["strike"], at["option_type"], at["ist_entry"])
                        at["_sim_entry_prem_ref"] = float(ref_p)
                    ex_reason = None
                    ex_prem = float(at["entry_opt"])
                    for spx in (o_px, l_px, h_px, c_px):
                        p_raw, _ = estimate_option_premium("CRUDEOIL", spx, at["strike"], at["option_type"], dt_py)
                        opt_px = max(0.05, round(float(at["entry_opt"]) + (float(p_raw) - at["_sim_entry_prem_ref"]), 2))
                        er, _ = UnifiedAITraderStrategy.evaluate_commodity_option_tick(at, opt_px, _CCFG)
                        if er:
                            ex_reason = er
                            ex_prem = float(at["sl"]) if ("SL" in er or "Stop Loss" in er) else float(at["target"])
                            break
                    if not ex_reason and (dt_py.hour, dt_py.minute) >= _CCFG["eod_squareoff_hhmm"]:
                        p_raw, _ = estimate_option_premium("CRUDEOIL", c_px, at["strike"], at["option_type"], dt_py)
                        ex_prem = max(0.05, round(float(at["entry_opt"]) + (float(p_raw) - at["_sim_entry_prem_ref"]), 2))
                        ex_reason = "23:25 EOD Square-Off"
                    ex = {
                        "exit_reason": ex_reason,
                        "exit_opt_pts": round(ex_prem - float(at["entry_opt"]), 2),
                        "trail_activated": False,
                    }
                else:
                    ex = UnifiedAITraderStrategy.evaluate_crude_position_exit(
                        entry_u=u_entry,
                        direction=at["direction"],
                        trail_active=at["trail_active"],
                        high_px=h_px,
                        low_px=l_px,
                        close_px=c_px,
                        now=dt_py,
                    )
                    if ex["trail_activated"]:
                        at["trail_active"] = True

                if ex["exit_reason"]:
                    exit_opt_pts = ex["exit_opt_pts"]
                    prem = at["entry_opt"]
                    ex_prem = max(0.05, round(prem + exit_opt_pts, 2))
                    lots = at["lots"]
                    qty = at["units"]
                    gross = round(exit_opt_pts * qty, 2)
                    charges = UnifiedAITraderStrategy.calculate_charges(lots, qty, is_commodity=True)
                    net = round(gross - charges, 2)

                    cur_bal += net
                    roi = (net / (prem * qty) * 100.0) if (prem * qty) > 0 else 0.0

                    tr_idx = len(trades) + 1
                    tr = TradeRecord(
                        id=f"CR_{tr_idx:04d}",
                        date=at["date"],
                        day=at["day"],
                        symbol="CRUDEOIL",
                        contract_symbol=at["contract"],
                        side="BULLISH" if is_call else "BEARISH",
                        action="BUY_CE" if is_call else "BUY_PE",
                        option_type="CE" if is_call else "PE",
                        strike=float(at["strike"]),
                        indicator=at["setup"],
                        probability=f"{int(at['prob'] * 100)}%",
                        entry_time=at["entry_time"],
                        entry_rate=round(prem, 2),
                        exit_time=dt_py.strftime("%H:%M:%S"),
                        exit_rate=ex_prem,
                        exit_reason=ex["exit_reason"],
                        points=round(exit_opt_pts, 2),
                        gross_pnl=gross,
                        charges=charges,
                        net_pnl=net,
                        roi_pct=round(roi, 2),
                        lots=lots,
                        units=qty,
                        metadata={
                            "ml_score": round(at["prob"], 4),
                            "p_chop": round(at["p_chop"], 4),
                            "rsi": round(at["rsi"], 2),
                            "macd_hist": round(at["macd_hist"], 2),
                            "spot_at_entry": round(u_entry, 2),
                            "exit_underlying": round(u_entry + (exit_opt_pts / cfg["delta"] if is_call else -exit_opt_pts / cfg["delta"]), 2),
                            "strategy_name": at["setup"],
                            "contract": at["contract"],
                            "segment": "MCX Commodity"
                        }
                    )
                    trades.append(tr)
                    equity_curve.append({
                        "time": f"{at['date']} {dt_py.strftime('%H:%M')}",
                        "balance": round(cur_bal, 2),
                        "pnl": net,
                        "trade_id": tr.id
                    })

                    last_exit_dt = dt_py
                    day_trades_cnt += 1
                    consecutive_losses, day_paused_until, day_stopped = UnifiedAITraderStrategy.advance_crude_loss_lockdown(
                        net_pnl=net,
                        exit_dt=dt_py,
                        consecutive_losses=consecutive_losses,
                    )
                    active_trade = None
                continue

            # New Entry Evaluation Rules (shared hours, cooldown, lockdown & decision logic)
            if not UnifiedAITraderStrategy.is_crude_entry_window_open(dt_py):
                continue
            if day_stopped:
                continue
            if day_paused_until is not None and dt_py < day_paused_until:
                continue
            if max_trades_day > 0 and day_trades_cnt >= max_trades_day:
                continue
            if any(start_t <= hm_str < end_t for start_t, end_t in blocked_intervals):
                continue
            if last_exit_dt is not None and (dt_py - last_exit_dt).total_seconds() < cfg["cooldown_seconds"]:
                continue

            p_chop = float(row["p_chop"])
            rsi_val = float(row["rsi"])
            macd_hist_val = float(row["macd_hist"])

            signal_dir, prob_val, setup_name = UnifiedAITraderStrategy.evaluate_crude_bar_decision(
                o_px=o_px,
                h_px=h_px,
                l_px=l_px,
                c_px=c_px,
                ema_9=float(row["ema9"]),
                ema_20=float(row["ema20"]),
                h30=float(row["h30"]),
                l30=float(row["l30"]),
                p_chop=p_chop,
                p_bull=float(row["p_bull"]),
                p_bear=float(row["p_bear"]),
                rsi_val=rsi_val,
                macd_hist_val=macd_hist_val,
            )
            if not signal_dir or not setup_name:
                continue

            plan = UnifiedAITraderStrategy.build_crude_entry_plan(
                spot_price=c_px,
                direction=signal_dir,
                now=dt_py,
                capital=cur_bal,
                available_capital=cur_bal,
                sizing_mode=sizing_mode,
            )
            if not plan["allowed"] or plan["lots"] <= 0:
                continue

            from trading_engine.core.sync_switches import load_sync_switches
            _en_dt = (dt_py + timedelta(minutes=1)) if load_sync_switches().get("d04_entry_on_bar_close", True) else dt_py
            active_trade = {
                "date": d_str,
                "day": _en_dt.strftime("%A"),
                "entry_time": _en_dt.strftime("%H:%M:%S"),
                "direction": signal_dir,
                "contract": plan["contract_symbol"],
                "strike": plan["strike"],
                "option_type": plan["option_type"],
                "ist_entry": _en_dt,
                "setup": setup_name,
                "prob": prob_val,
                "p_chop": p_chop,
                "rsi": rsi_val,
                "macd_hist": macd_hist_val,
                "entry_u": c_px,
                "entry_opt": plan["est_prem"],
                "entry_price": plan["est_prem"],
                "target": plan["target_opt"],
                "sl": plan["sl_opt"],
                "opt_tgt_pts": plan["opt_tgt_pts"],
                "opt_sl_pts": plan["opt_sl_pts"],
                "opt_trail_pts": plan["opt_trail_pts"],
                "lots": plan["lots"],
                "units": plan["units"],
                "trail_active": False
            }

        # 3. Generate Scorecard
        scorecard = ScorecardGenerator.generate(
            trades=trades,
            equity_curve=equity_curve,
            initial_capital=capital,
            parameters=base_params
        )

        generated_csv_name = None
        if recompute_signals and trades:
            LOCAL_BENCHMARK_DIR.mkdir(parents=True, exist_ok=True)
            timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")
            clean_from = date_from.replace("-", "")
            clean_to = date_to.replace("-", "")
            generated_csv_name = f"CRUDEOIL_dynamic_{clean_from}_{clean_to}_{timestamp_str}_trades.csv"
            out_path = LOCAL_BENCHMARK_DIR / generated_csv_name
            records_list = [
                {
                    "entry_time": f"{t.date} {t.entry_time}",
                    "exit_time": f"{t.date} {t.exit_time}",
                    "symbol": t.contract_symbol,
                    "direction": "CALL" if t.option_type == "CE" else "PUT",
                    "strategy": t.indicator,
                    "entry_price": float(t.metadata.get("spot_at_entry") or t.strike),
                    "exit_price": float(t.metadata.get("exit_underlying") or t.strike),
                    "stop_loss": round(t.entry_rate - cfg["opt_sl_pts"], 2),
                    "target": round(t.entry_rate + cfg["opt_tgt_pts"], 2),
                    "quantity": t.units,
                    "n_legs": 1,
                    "option_premium": t.entry_rate,
                    "transaction_costs": t.charges,
                    "pnl": t.net_pnl,
                    "result": "WIN" if t.net_pnl > 0 else "LOSS",
                    "ml_score": float(t.metadata.get("ml_score") or 0.70),
                    "flow_score": 0.5,
                    "tech_score": 1.0,
                    "final_score": float(t.metadata.get("ml_score") or 0.70),
                }
                for t in trades
            ]
            exp_df = pd.DataFrame(records_list)
            exp_df.to_csv(out_path, index=False)

        scorecard["generated_csv"] = generated_csv_name
        scorecard["is_recomputed"] = recompute_signals
        if "summary" in scorecard and isinstance(scorecard["summary"], dict):
            scorecard["summary"]["generated_csv"] = generated_csv_name
            scorecard["summary"]["is_recomputed"] = recompute_signals

        # Attach spot candles for the requested date window (cap at 1875 latest bars)
        df_vis = df[(df["date_str"] >= date_from) & (df["date_str"] <= date_to)]
        if len(df_vis) > 1875:
            df_vis = df_vis.iloc[-1875:]
        scorecard["spotCandles"] = [
            {
                "time": str(r["datetime"])[:16],
                "open": float(r["open"]),
                "high": float(r["high"]),
                "low": float(r["low"]),
                "close": float(r["close"]),
                "volume": float(r["volume"])
            }
            for _, r in df_vis.iterrows()
        ]
        return scorecard

    @classmethod
    def load_gold_candles(cls, date_from: str, date_to: str, warmup_days: int = 4) -> pd.DataFrame:
        """Loads 1-minute historical GOLD candles from CSV."""
        from datetime import datetime, timedelta, timedelta
        import pandas as pd

        d_from = datetime.strptime(date_from[:10], "%Y-%m-%d") - timedelta(days=warmup_days)
        start_str = d_from.strftime("%Y-%m-%d 00:00:00")
        end_str = f"{date_to[:10]} 23:59:59"

        candidates = [
            PROJECT_ROOT / "data" / "historical" / "GOLD_1min_3years.csv",
            Path("/opt/quant-trade-copilot/data/historical/GOLD_1min_3years.csv"),
            Path("data/historical/GOLD_1min_3years.csv"),
        ]
        target_csv = next((p for p in candidates if p.exists()), None)
        if not target_csv:
            return pd.DataFrame()

        df_raw = pd.read_csv(target_csv)
        ts_col = "datetime" if "datetime" in df_raw.columns else ("timestamp" if "timestamp" in df_raw.columns else None)
        if not ts_col:
            return pd.DataFrame()

        df_raw["dt"] = pd.to_datetime(df_raw[ts_col])
        df_raw = df_raw.sort_values("dt").drop_duplicates(subset=["dt"], keep="last").reset_index(drop=True)
        df_sub = df_raw[(df_raw["dt"] >= start_str) & (df_raw["dt"] <= end_str)].copy().reset_index(drop=True)
        df_sub["datetime"] = df_sub["dt"].dt.strftime("%Y-%m-%d %H:%M:%S")
        df_sub["volume"] = df_sub["volume"].fillna(0).astype(float)
        return df_sub

    @classmethod
    def _run_gold_backtest(cls, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Executes event-driven MCX GOLD backtest by delegating 100% of feature prep,
        signal/filter decisions, position sizing, exit/trailing rules, and lockdown logic
        to UnifiedAITraderStrategy (Single Source of Truth shared with Paper & Live).
        """
        cfg = UnifiedAITraderStrategy.GOLD_CONFIG
        date_from = str(params.get("dateFrom") or params.get("startDate") or "2026-05-12").strip()[:10]
        date_to = str(params.get("dateTo") or params.get("endDate") or "2026-11-12").strip()[:10]
        capital = float(params.get("capital") or 50000.0)
        sizing_mode = str(params.get("sizingMode") or params.get("sizing_mode") or "compounding_7pct").strip()
        from trading_engine.core.sync_switches import load_sync_switches
        _def_max_t = int(load_sync_switches().get("r04_unified_max_trades_per_day", 0))
        raw_max_trades = params.get("maxTradesPerDay", params.get("max_trades_per_day", _def_max_t))
        try:
            max_trades_day = int(raw_max_trades) if raw_max_trades is not None and str(raw_max_trades).lower() not in ("0", "all", "none", "uncapped") else 0
        except Exception:
            max_trades_day = 4

        from trading_engine.core.trading_rules import resolve_recompute_signals
        recompute_signals = resolve_recompute_signals(params)

        df = cls.load_gold_candles(date_from, date_to, warmup_days=4)
        base_params = {
            "symbol": "GOLD",
            "strategy": "🤖 1H-Trend Bullion XGBoost (MCX Gold)",
            "dateFrom": date_from,
            "dateTo": date_to,
            "capital": capital,
            "sizingMode": sizing_mode,
            "maxTradesPerDay": max_trades_day,
            "tradingWindow": (
                f"14:00 to 23:25 IST (Chop < {int(cfg['max_chop_prob'] * 100)}% "
                f"| SL {int(cfg['sl_u'])} / TGT {int(cfg['tgt_u'])})"
            ),
            "recomputeSignals": recompute_signals,
        }

        if df.empty or len(df) < 35:
            res = ScorecardGenerator.generate([], [], capital, base_params)
            res["spotCandles"] = []
            return res

        evaluator = UnifiedAITraderStrategy()
        df = evaluator.prepare_gold_indicator_frame(df, predict_all_rows=True)

        risk_rules = cls._load_risk_and_segment_rules(params, segment_key="gold")
        blocked_intervals = risk_rules["blocked_intervals"]

        trades: List[TradeRecord] = []
        equity_curve: List[Dict[str, Any]] = [{
            "time": f"{date_from} 09:00",
            "balance": round(capital, 2),
            "pnl": 0.0,
            "trade_id": "INIT"
        }]

        cur_bal = capital
        active_trade: Optional[Dict[str, Any]] = None
        last_exit_dt: Optional[datetime] = None
        current_day = ""
        day_trades_cnt = 0
        consecutive_losses = 0
        day_paused_until: Optional[datetime] = None
        day_stopped = False

        if "date_str" not in df.columns:
            df["date_str"] = df["dt"].dt.strftime("%Y-%m-%d")

        for idx in range(30, len(df)):
            row = df.iloc[idx]
            dt_py = row["dt"].to_pydatetime()
            d_str = row["date_str"]

            if d_str != current_day:
                current_day = d_str
                day_trades_cnt = 0
                consecutive_losses = 0
                day_paused_until = None
                day_stopped = False

            in_eval_range = (d_str >= date_from) and (d_str <= date_to)
            c_px = float(row["close"])
            h_px = float(row["high"])
            l_px = float(row["low"])
            o_px = float(row["open"])

            # 1. Manage Active Position
            if active_trade is not None:
                is_long = active_trade["direction"] == "CALL"
                entry_u = active_trade["entry_u"]

                if active_trade.get("is_option_mode"):
                    delta = float(cfg.get("delta", 0.55))
                    entry_opt = float(active_trade["entry_price"])
                    exit_triggered = False
                    exit_price_opt = entry_opt
                    exit_reason = ""
                    spot_seq = (o_px, l_px, h_px, c_px) if is_long else (o_px, h_px, l_px, c_px)
                    for spx in spot_seq:
                        du = (spx - entry_u) if is_long else (entry_u - spx)
                        opt_px = max(0.05, round(entry_opt + du * delta, 2))
                        er, _ = evaluator.evaluate_commodity_option_tick(active_trade, opt_px, cfg)
                        if er:
                            exit_triggered = True
                            exit_price_opt = float(active_trade["sl"]) if ("SL" in er or "Stop Loss" in er) else float(active_trade["target"])
                            exit_reason = er
                            break
                    if not exit_triggered and evaluator.is_gold_squareoff_time(dt_py):
                        du = (c_px - entry_u) if is_long else (entry_u - c_px)
                        exit_triggered = True
                        exit_price_opt = max(0.05, round(entry_opt + du * delta, 2))
                        exit_reason = "23:25 EOD Square-Off"
                    if exit_triggered:
                        pts = round(exit_price_opt - entry_opt, 2)
                        lot_sz = int(active_trade.get("lot_size", cfg["lot_size"]))
                        lots = active_trade["lots"]
                        gross = round(pts * lot_sz * lots, 2)
                        charges = round(lots * float(cfg["brokerage_per_lot"]), 2)
                        net = round(gross - charges, 2)
                        cur_bal = round(cur_bal + net, 2)

                        consecutive_losses, day_paused_until, day_stopped = cls._advance_loss_safeguard(
                            net, dt_py, consecutive_losses,
                            risk_rules["max_consec"], risk_rules["cooldown_mins"], risk_rules["pause_mins"],
                            loss_streak_stop=risk_rules["loss_streak_stop"],
                        )

                        if in_eval_range:
                            tr_idx = len(trades) + 1
                            is_call = is_long
                            roi = (net / (entry_opt * lot_sz * lots) * 100.0) if (entry_opt * lot_sz * lots) > 0 else 0.0
                            rec = TradeRecord(
                                id=f"GD_{tr_idx:04d}",
                                date=d_str,
                                day=active_trade["day"],
                                symbol=active_trade["contract"],
                                direction="BUY_CE" if is_call else "BUY_PE",
                                option_type="CE" if is_call else "PE",
                                strike=active_trade["strike"],
                                entry_time=f"{d_str} {active_trade['entry_time']}",
                                exit_time=f"{d_str} {dt_py.strftime('%H:%M:%S')}",
                                entry_price=round(entry_opt, 2),
                                exit_price=round(exit_price_opt, 2),
                                points=round(pts, 2),
                                lots=lots,
                                units=lots * lot_sz,
                                gross_pnl=gross,
                                charges=charges,
                                net_pnl=net,
                                roi_pct=round(roi, 2),
                                exit_reason=exit_reason,
                                result="WIN" if net > 0 else "LOSS",
                                ml_prob=active_trade["prob"],
                                metadata={
                                    "target": round(float(active_trade["target"]), 2),
                                    "stop_loss": round(float(active_trade["sl"]), 2),
                                    "strategy_name": active_trade["setup"],
                                    "contract": active_trade["contract"],
                                    "segment": "MCX Bullion"
                                }
                            )
                            trades.append(rec)
                            equity_curve.append({
                                "time": f"{d_str} {dt_py.strftime('%H:%M')}",
                                "balance": cur_bal,
                                "pnl": net,
                                "trade_id": rec.id
                            })

                        last_exit_dt = dt_py
                        day_trades_cnt += 1
                        active_trade = None
                    continue

                target_pts = float(cfg["tgt_u"])
                sl_pts = float(cfg["sl_u"])
                trail_trig = float(cfg["trail_trig_u"])
                trail_lock = float(cfg["trail_lock_u"])

                exit_triggered = False
                exit_price_u = c_px
                exit_reason = ""

                if is_long:
                    from trading_engine.core.sync_switches import load_sync_switches
                    if load_sync_switches().get("e01_crude_gold_tick_trailing", True) and not active_trade["trail_active"] and (h_px - entry_u) >= trail_trig:
                        active_trade["trail_active"] = True
                        active_trade["sl_u"] = entry_u + trail_lock

                    if h_px >= entry_u + target_pts:
                        exit_triggered = True
                        exit_price_u = entry_u + target_pts
                        exit_reason = "TARGET_HIT"
                    elif l_px <= active_trade["sl_u"]:
                        exit_triggered = True
                        exit_price_u = active_trade["sl_u"]
                        exit_reason = "TRAILING_STOP_HIT" if active_trade["trail_active"] else "STOP_LOSS_HIT"
                    elif evaluator.is_gold_squareoff_time(dt_py):
                        exit_triggered = True
                        exit_price_u = c_px
                        exit_reason = "EOD_SQUAREOFF"
                else:
                    from trading_engine.core.sync_switches import load_sync_switches
                    if load_sync_switches().get("e01_crude_gold_tick_trailing", True) and not active_trade["trail_active"] and (entry_u - l_px) >= trail_trig:
                        active_trade["trail_active"] = True
                        active_trade["sl_u"] = entry_u - trail_lock

                    if l_px <= entry_u - target_pts:
                        exit_triggered = True
                        exit_price_u = entry_u - target_pts
                        exit_reason = "TARGET_HIT"
                    elif h_px >= active_trade["sl_u"]:
                        exit_triggered = True
                        exit_price_u = active_trade["sl_u"]
                        exit_reason = "TRAILING_STOP_HIT" if active_trade["trail_active"] else "STOP_LOSS_HIT"
                    elif evaluator.is_gold_squareoff_time(dt_py):
                        exit_triggered = True
                        exit_price_u = c_px
                        exit_reason = "EOD_SQUAREOFF"

                if exit_triggered:
                    pts = (exit_price_u - entry_u) if is_long else (entry_u - exit_price_u)
                    lot_sz = int(cfg["lot_size"])
                    lots = active_trade["lots"]
                    gross = round(pts * lot_sz * lots, 2)
                    charges = round(lots * float(cfg["brokerage_per_lot"]), 2)
                    net = round(gross - charges, 2)
                    cur_bal = round(cur_bal + net, 2)

                    consecutive_losses, day_paused_until, day_stopped = cls._advance_loss_safeguard(
                        net, dt_py, consecutive_losses,
                        risk_rules["max_consec"], risk_rules["cooldown_mins"], risk_rules["pause_mins"],
                        loss_streak_stop=risk_rules["loss_streak_stop"],
                    )

                    if in_eval_range:
                        tr_idx = len(trades) + 1
                        is_call = is_long
                        roi = (net / (entry_u * lot_sz * lots) * 100.0) if (entry_u * lot_sz * lots) > 0 else 0.0
                        rec = TradeRecord(
                            id=f"GD_{tr_idx:04d}",
                            date=active_trade["date"],
                            day=active_trade["day"],
                            symbol="GOLD",
                            contract_symbol=active_trade["contract"],
                            side="BULLISH" if is_call else "BEARISH",
                            action="BUY_FUT" if is_call else "SELL_FUT",
                            option_type="CE" if is_call else "PE",
                            strike=float(active_trade["strike"]),
                            indicator=active_trade["setup"],
                            probability=f"{active_trade['prob']}%",
                            entry_time=active_trade["entry_time"],
                            entry_rate=round(entry_u, 2),
                            exit_time=dt_py.strftime("%H:%M:%S"),
                            exit_rate=round(exit_price_u, 2),
                            exit_reason=exit_reason,
                            points=round(pts, 2),
                            gross_pnl=gross,
                            charges=charges,
                            net_pnl=net,
                            roi_pct=round(roi, 2),
                            lots=lots,
                            units=active_trade["units"],
                            metadata={
                                "ml_score": round(active_trade["prob"] / 100.0, 4),
                                "p_chop": round(active_trade["p_chop"], 4),
                                "rsi": round(active_trade["rsi"], 2),
                                "macd_hist": round(active_trade["macd_hist"], 2),
                                "spot_at_entry": round(entry_u, 2),
                                "exit_underlying": round(exit_price_u, 2),
                                "target": round(entry_u + target_pts if is_call else entry_u - target_pts, 2),
                                "stop_loss": round(active_trade["sl_u"], 2),
                                "strategy_name": active_trade["setup"],
                                "contract": active_trade["contract"],
                                "segment": "MCX Commodity"
                            }
                        )
                        trades.append(rec)
                        equity_curve.append({
                            "time": f"{d_str} {dt_py.strftime('%H:%M')}",
                            "balance": cur_bal,
                            "pnl": net,
                            "trade_id": rec.id
                        })

                    last_exit_dt = dt_py
                    day_trades_cnt += 1
                    active_trade = None
                continue

            if not in_eval_range or active_trade is not None:
                continue

            # 2. Check Entry Filters
            if day_stopped or (max_trades_day > 0 and day_trades_cnt >= max_trades_day):
                continue
            if day_paused_until and dt_py < day_paused_until:
                continue
            if last_exit_dt and (dt_py - last_exit_dt).total_seconds() < cfg["cooldown_seconds"]:
                continue
            if not evaluator.can_enter_gold(dt_py):
                continue

            t_hhmm = dt_py.strftime("%H:%M")
            if any(b_start <= t_hhmm <= b_end for b_start, b_end in blocked_intervals):
                continue

            t1h = int(row.get("trend_1h", 0))
            p_chop = float(row.get("p_chop", 0.33))
            p_bull = float(row.get("p_bull", 0.33))
            p_bear = float(row.get("p_bear", 0.33))
            rsi_val = float(row.get("rsi", 50.0))
            vol_r = float(row.get("volume_ratio", 1.0))
            ema_9 = float(row.get("ema9", c_px))
            ema_20 = float(row.get("ema20", c_px))

            signal_dir, ml_score, setup_name = evaluator.evaluate_gold_bar_decision(
                o_px=o_px, h_px=h_px, l_px=l_px, c_px=c_px,
                ema_9=ema_9, ema_20=ema_20, t1h=t1h,
                p_chop=p_chop, p_bull=p_bull, p_bear=p_bear,
                rsi_val=rsi_val, vol_r=vol_r, hour=dt_py.hour
            )
            if not signal_dir:
                continue

            lots = evaluator.calculate_lots(cur_bal, cfg["risk_pct"], cfg["sl_u"] * cfg["lot_size"], cfg["max_lots"])
            if sizing_mode == "fixed_1":
                lots = 1
            units = lots * int(cfg["lot_size"])

            day_trades_cnt += 1
            prob_val = int(ml_score * 100) if ml_score > 0 else 85
            is_call = signal_dir == "CALL"

            from trading_engine.core.sync_switches import load_sync_switches
            _sw = load_sync_switches()
            _en_dt = (dt_py + timedelta(minutes=1)) if _sw.get("d04_entry_on_bar_close", True) else dt_py
            if _sw.get("p04_gold_options_mode", True):
                _g_plan = evaluator.build_gold_entry_plan(
                    spot_price=c_px,
                    direction=signal_dir,
                    now=_en_dt,
                    capital=cur_bal,
                    available_capital=cur_bal,
                    risk_pct=cfg["risk_pct"] * 100.0,
                    require_real_data=False,
                    use_live_bus=False,
                )
                if not _g_plan.get("allowed"):
                    continue
                if sizing_mode == "fixed_1":
                    _g_lots = 1
                    _g_units = int(_g_plan["lot_size"])
                else:
                    _g_lots = int(_g_plan["lots"])
                    _g_units = int(_g_plan["units"])
                day_trades_cnt += 1
                active_trade = {
                    "date": d_str,
                    "day": _en_dt.strftime("%A"),
                    "entry_time": _en_dt.strftime("%H:%M:%S"),
                    "direction": signal_dir,
                    "is_option_mode": True,
                    "contract": _g_plan["contract_symbol"],
                    "strike": _g_plan["strike"],
                    "setup": setup_name,
                    "prob": prob_val,
                    "entry_u": c_px,
                    "entry_price": float(_g_plan["est_prem"]),
                    "target": float(_g_plan["target_opt"]),
                    "sl": float(_g_plan["sl_opt"]),
                    "peak_price": float(_g_plan["est_prem"]),
                    "lots": _g_lots,
                    "units": _g_units,
                    "lot_size": int(_g_plan["lot_size"]),
                    "trail_active": False,
                }
                continue

            active_trade = {
                "date": d_str,
                "day": _en_dt.strftime("%A"),
                "entry_time": _en_dt.strftime("%H:%M:%S"),
                "direction": signal_dir,
                "contract": "GOLD MKT FUT",
                "strike": round(c_px, -2),
                "setup": setup_name,
                "prob": prob_val,
                "p_chop": round(p_chop, 4),
                "rsi": round(rsi_val, 2),
                "macd_hist": round(float(row.get("macd_hist", 0.0)), 2),
                "entry_u": c_px,
                "sl_u": c_px - cfg["sl_u"] if is_call else c_px + cfg["sl_u"],
                "lots": lots,
                "units": units,
                "trail_active": False
            }

        scorecard = ScorecardGenerator.generate(
            trades=trades,
            equity_curve=equity_curve,
            initial_capital=capital,
            parameters=base_params
        )

        generated_csv_name = None
        if recompute_signals and trades:
            LOCAL_BENCHMARK_DIR.mkdir(parents=True, exist_ok=True)
            timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")
            clean_from = date_from.replace("-", "")
            clean_to = date_to.replace("-", "")
            generated_csv_name = f"GOLD_dynamic_{clean_from}_{clean_to}_{timestamp_str}_trades.csv"
            out_path = LOCAL_BENCHMARK_DIR / generated_csv_name
            records_list = [
                {
                    "entry_time": f"{t.date} {t.entry_time}",
                    "exit_time": f"{t.date} {t.exit_time}",
                    "symbol": t.contract_symbol,
                    "direction": "CALL" if t.side == "BULLISH" else "PUT",
                    "strategy": t.indicator,
                    "entry_price": float(t.metadata.get("spot_at_entry") or t.strike),
                    "exit_price": float(t.metadata.get("exit_underlying") or t.strike),
                    "stop_loss": float(t.metadata.get("stop_loss") or (t.entry_rate - cfg["sl_u"])),
                    "target": float(t.metadata.get("target") or (t.entry_rate + cfg["tgt_u"])),
                    "quantity": t.units,
                    "n_legs": 1,
                    "option_premium": t.entry_rate,
                    "transaction_costs": t.charges,
                    "pnl": t.net_pnl,
                    "result": "WIN" if t.net_pnl > 0 else "LOSS",
                    "ml_score": float(t.metadata.get("ml_score") or 0.85),
                    "flow_score": 0.5,
                    "tech_score": 1.0,
                    "final_score": float(t.metadata.get("ml_score") or 0.85),
                }
                for t in trades
            ]
            exp_df = pd.DataFrame(records_list)
            exp_df.to_csv(out_path, index=False)

        scorecard["generated_csv"] = generated_csv_name
        scorecard["is_recomputed"] = recompute_signals
        if "summary" in scorecard and isinstance(scorecard["summary"], dict):
            scorecard["summary"]["generated_csv"] = generated_csv_name
            scorecard["summary"]["is_recomputed"] = recompute_signals

        df_vis = df[(df["date_str"] >= date_from) & (df["date_str"] <= date_to)]
        if len(df_vis) > 1875:
            df_vis = df_vis.iloc[-1875:]
        scorecard["spotCandles"] = [
            {
                "time": str(r["datetime"])[:16],
                "open": float(r["open"]),
                "high": float(r["high"]),
                "low": float(r["low"]),
                "close": float(r["close"]),
                "volume": float(r["volume"])
            }
            for _, r in df_vis.iterrows()
        ]
        return scorecard

    @classmethod
    def load_sensex_candles(cls, date_from: str, date_to: str, warmup_days: int = 4) -> pd.DataFrame:
        """Loads 1-minute historical BSE SENSEX candles from CSV or TimescaleDB."""
        from datetime import datetime, timedelta
        import pandas as pd

        d_from = datetime.strptime(date_from[:10], "%Y-%m-%d") - timedelta(days=warmup_days)
        start_str = d_from.strftime("%Y-%m-%d 00:00:00")
        end_str = f"{date_to[:10]} 23:59:59"

        candidates = [
            PROJECT_ROOT / "data" / "historical" / "SENSEX_1min_3years.csv",
            Path("/opt/quant-trade-copilot/data/historical/SENSEX_1min_3years.csv"),
            Path("data/historical/SENSEX_1min_3years.csv"),
        ]
        target_csv = next((p for p in candidates if p.exists()), None)
        if not target_csv:
            return pd.DataFrame()

        df_raw = pd.read_csv(target_csv)
        ts_col = "datetime" if "datetime" in df_raw.columns else ("timestamp" if "timestamp" in df_raw.columns else None)
        if not ts_col:
            return pd.DataFrame()

        df_raw["dt"] = pd.to_datetime(df_raw[ts_col])
        df_raw = df_raw.sort_values("dt").drop_duplicates(subset=["dt"], keep="last").reset_index(drop=True)
        df_sub = df_raw[(df_raw["dt"] >= start_str) & (df_raw["dt"] <= end_str)].copy().reset_index(drop=True)
        df_sub["datetime"] = df_sub["dt"].dt.strftime("%Y-%m-%d %H:%M:%S")
        df_sub["volume"] = df_sub["volume"].fillna(0).astype(float)
        return df_sub

    @classmethod
    def _simulate_sensex_period(
        cls,
        sim_start: str,
        sim_end: str,
        max_trades_day: int = 4,
        blocked_intervals: Optional[List[Tuple[str, str]]] = None
    ) -> pd.DataFrame:
        """
        Dynamically executes walk-forward BSE SENSEX setups on spot candles
        using UnifiedAITraderStrategy (SSOT) with XGBoost Macro Model + balanced CALL/PUT setups:
          1. Macro Model Bullish Signal (CALL)
          2. BTC-01 Bull-Trend Continuation (CALL)
          3. BRR-01 Bear-Trap Reversal (CALL)
          4. Macro Model Bearish Signal (PUT)
          5. Bearish Momentum Breakdown (PUT)
        Includes dynamic breakeven trailing stop loss and circuit breaker protection.
        """
        try:
            from trading_engine.quant_core.option_pricing import get_canonical_contract_info, estimate_option_premium
            from trading_engine.backtest_engine.feeder import BacktestFeeder

            # Warm-up 7 days before sim_start; always prefer BacktestFeeder (complete 375-bar DB/archive)
            warmup_start = (pd.to_datetime(sim_start) - pd.Timedelta(days=7)).strftime("%Y-%m-%d")
            feeder = BacktestFeeder()
            df = feeder.load_spot_candles("SENSEX", warmup_start, sim_end)
            if df.empty or len(df) < 30:
                df = cls.load_sensex_candles(warmup_start, sim_end, warmup_days=4)
            if df.empty or len(df) < 30:
                return pd.DataFrame()

            evaluator = UnifiedAITraderStrategy.get_instance()
            featured_df = evaluator.prepare_sensex_indicator_frame(df, predict_all_rows=True)
            if featured_df.empty:
                return pd.DataFrame()

            featured_df = featured_df.copy()
            ts_col = "datetime" if "datetime" in featured_df.columns else "timestamp"
            ts_series = pd.to_datetime(featured_df[ts_col])
            if ts_series.dt.tz is not None:
                featured_df["ist_time"] = ts_series.dt.tz_convert("Asia/Kolkata")
            else:
                featured_df["ist_time"] = ts_series

            featured_df["date_str"] = featured_df["ist_time"].dt.strftime("%Y-%m-%d")
            featured_df["hm_str"] = featured_df["ist_time"].dt.strftime("%H:%M")

            closes = featured_df["close"]
            highs = featured_df["high"]
            lows = featured_df["low"]
            opens = featured_df["open"]

            ema_9 = featured_df["ema9"] if "ema9" in featured_df.columns else closes.ewm(span=9, adjust=False).mean()
            ema_20 = featured_df["ema20"] if "ema20" in featured_df.columns else closes.ewm(span=20, adjust=False).mean()
            rsi_series = featured_df["rsi"] if "rsi" in featured_df.columns else closes.rolling(14).mean()
            macd_hist_series = featured_df["macd_hist"] if "macd_hist" in featured_df.columns else closes.diff()
            prev_macd_hist = macd_hist_series.shift(1).fillna(0.0)
            boll_series = featured_df["bollinger_pct"] if "bollinger_pct" in featured_df.columns else pd.Series(0.5, index=featured_df.index)

            trend_1h_series = featured_df["trend_1h"] if "trend_1h" in featured_df.columns else pd.Series(0, index=featured_df.index)
            p_chop_series = featured_df["p_chop"] if "p_chop" in featured_df.columns else pd.Series(0.33, index=featured_df.index)
            p_bull_series = featured_df["p_bull"] if "p_bull" in featured_df.columns else pd.Series(0.33, index=featured_df.index)
            p_bear_series = featured_df["p_bear"] if "p_bear" in featured_df.columns else pd.Series(0.33, index=featured_df.index)

            tr = pd.concat([highs - lows, (highs - closes.shift(1)).abs(), (lows - closes.shift(1)).abs()], axis=1).max(axis=1)
            atr_14 = tr.rolling(14, min_periods=5).mean().fillna(40.0)

            trades_list: List[Dict[str, Any]] = []
            active_trade: Optional[Dict[str, Any]] = None
            day_trade_cnt = 0
            consec_losses = 0
            last_day = ""
            last_exit_idx = -999
            last_exit_dt: Optional[datetime] = None
            day_open = 0.0

            for i in range(25, len(featured_df)):
                row = featured_df.iloc[i]
                d_str = row["date_str"]
                hm = row["hm_str"]
                dt_py = row["ist_time"].to_pydatetime() if hasattr(row["ist_time"], "to_pydatetime") else row["ist_time"]

                if d_str < sim_start:
                    continue

                if d_str != last_day:
                    last_day = d_str
                    day_trade_cnt = 0
                    consec_losses = 0
                    active_trade = None
                    last_exit_idx = -999
                    last_exit_dt = None
                    day_open = float(opens.iloc[i])

                c = float(closes.iloc[i])
                h = float(highs.iloc[i])
                l = float(lows.iloc[i])
                o = float(opens.iloc[i])

                if active_trade:
                    at = active_trade
                    from trading_engine.core.sync_switches import is_switch_enabled
                    from trading_engine.quant_core.strategies.unified_ai_trader import SENSEX_STRATEGY_CONFIG as _SCFG
                    if is_switch_enabled("e02_sensex_3stage_trailing", True) and "strike" in at:
                        if "_sim_entry_prem_ref" not in at:
                            ref_p, _ = estimate_option_premium("SENSEX", at["spot_entry"], at["strike"], at["option_type"], at["ist_entry"])
                            at["_sim_entry_prem_ref"] = float(ref_p)
                            at["entry_price"] = float(at["option_premium"])
                        ex_reason = None
                        ex_prem = float(at["option_premium"])
                        for spx in (o, l, h, c):
                            p_raw, _ = estimate_option_premium("SENSEX", spx, at["strike"], at["option_type"], dt_py)
                            opt_px = max(0.5, round(float(at["option_premium"]) + (float(p_raw) - at["_sim_entry_prem_ref"]), 2))
                            er, epx, _ = UnifiedAITraderStrategy.evaluate_sensex_option_tick(at, opt_px, _SCFG, now=dt_py)
                            if er:
                                ex_reason = er
                                ex_prem = epx
                                break
                        if not ex_reason and dt_py.hour == 15 and dt_py.minute >= 15:
                            p_raw, _ = estimate_option_premium("SENSEX", c, at["strike"], at["option_type"], dt_py)
                            ex_prem = max(0.5, round(float(at["option_premium"]) + (float(p_raw) - at["_sim_entry_prem_ref"]), 2))
                            ex_reason = "15:15 Auto Square-Off"
                        if ex_reason:
                            prem = float(at["option_premium"])
                            is_win = (ex_prem > prem)
                            at["ist_exit"] = dt_py
                            at["exit_time"] = dt_py.strftime("%Y-%m-%d %H:%M:%S")
                            at["exit_price"] = ex_prem
                            at["exit_reason"] = ex_reason
                            at["result"] = "WIN" if is_win else "LOSS"
                            at["pnl"] = round((ex_prem - prem) * at["quantity"], 2)
                            trades_list.append(at)
                            consec_losses = 0 if is_win else (consec_losses + 1)
                            active_trade = None
                            last_exit_idx = i
                            day_trade_cnt += 1
                        continue

                    ex = UnifiedAITraderStrategy.evaluate_sensex_position_exit(
                        entry_u=at["spot_entry"],
                        direction=at["direction"],
                        trail_active=at.get("trail_active", False),
                        high_px=h,
                        low_px=l,
                        close_px=c,
                        now=dt_py,
                    )
                    if ex["trail_activated"]:
                        at["trail_active"] = True

                    if ex["exit_reason"]:
                        exit_opt_pts = ex["exit_opt_pts"]
                        prem = at["option_premium"]
                        ex_prem = max(0.5, round(prem + exit_opt_pts, 2))
                        is_win = (exit_opt_pts > 0)

                        at["ist_exit"] = dt_py
                        at["exit_time"] = dt_py.strftime("%Y-%m-%d %H:%M:%S")
                        at["exit_price"] = ex_prem
                        at["result"] = "WIN" if is_win else "LOSS"
                        at["pnl"] = round((ex_prem - prem) * at["quantity"], 2)
                        trades_list.append(at)

                        if is_win:
                            consec_losses = 0
                        else:
                            consec_losses += 1

                        active_trade = None
                        last_exit_idx = i
                        last_exit_dt = dt_py
                        day_trade_cnt += 1
                    continue

                from trading_engine.quant_core.strategies.unified_ai_trader import SENSEX_STRATEGY_CONFIG as _SCFG
                _s_start = f"{_SCFG['entry_start_hhmm'][0]:02d}:{_SCFG['entry_start_hhmm'][1]:02d}"
                _s_end = f"{_SCFG['entry_cutoff_hhmm'][0]:02d}:{_SCFG['entry_cutoff_hhmm'][1]:02d}"
                if not (_s_start <= hm <= _s_end):
                    continue
                if max_trades_day > 0 and day_trade_cnt >= max_trades_day:
                    continue
                if consec_losses >= 3:
                    continue
                if blocked_intervals and any(start_t <= hm < end_t for start_t, end_t in blocked_intervals):
                    continue
                _sx_cd_secs = float(_SCFG.get("cooldown_seconds", 600))
                if last_exit_dt is not None:
                    if (dt_py.replace(tzinfo=None) - last_exit_dt.replace(tzinfo=None)).total_seconds() < _sx_cd_secs:
                        continue
                elif (i - last_exit_idx) < 10:
                    continue

                last_c = c
                last_o = o
                rsi_val = float(rsi_series.iloc[i])
                boll_val = float(boll_series.iloc[i])
                m_hist = float(macd_hist_series.iloc[i])
                p_m_hist = float(prev_macd_hist.iloc[i])
                e9_val = float(ema_9.iloc[i])
                e20_val = float(ema_20.iloc[i])
                t1h_val = int(trend_1h_series.iloc[i])
                p_chop_val = float(p_chop_series.iloc[i])
                if p_chop_val >= _SCFG["max_chop_prob"]:
                    continue
                p_bull_val = float(p_bull_series.iloc[i])
                p_bear_val = float(p_bear_series.iloc[i])
                if not ((e9_val >= e20_val) or (e9_val <= e20_val)):
                    continue
                _dom_b = p_bull_val / max(1e-6, p_bull_val + p_bear_val)
                _dom_p = p_bear_val / max(1e-6, p_bull_val + p_bear_val)
                sx_tested_ribbon = bool(float(lows.iloc[max(0, i - 2) : i + 1].min()) <= e9_val * 1.001)
                sx_tested_ribbon_put = bool(float(highs.iloc[max(0, i - 2) : i + 1].max()) >= e9_val * 0.999)
                _can_call = (e9_val >= e20_val) and (((last_c > last_o) and (45.0 <= rsi_val <= 68.0) and (sx_tested_ribbon or l <= e20_val * 1.001)) or (_dom_b >= _SCFG["min_ml_score"]))
                _can_put = (e9_val <= e20_val) and (((last_c < last_o) and (32.0 <= rsi_val <= 55.0) and (sx_tested_ribbon_put or h >= e20_val * 0.999)) or (_dom_p >= _SCFG["min_ml_score"]))
                if not (_can_call or _can_put):
                    continue
                sx_slice = featured_df.iloc[max(0, i - 180) : i + 1]
                sx_struct = UnifiedAITraderStrategy.compute_nifty_market_structure(sx_slice)

                sig_dir, score, strat_name = UnifiedAITraderStrategy.evaluate_sensex_bar_decision(
                    o_px=last_o,
                    h_px=h,
                    l_px=l,
                    c_px=last_c,
                    ema_9=e9_val,
                    ema_20=e20_val,
                    t1h=t1h_val,
                    p_chop=p_chop_val,
                    p_bull=p_bull_val,
                    p_bear=p_bear_val,
                    rsi_val=rsi_val,
                    vol_r=1.0,
                    hour=dt_py.hour,
                    minute=dt_py.minute,
                    prev_c=float(closes.iloc[i-1]),
                    day_open=day_open,
                    macd_hist=m_hist,
                    prev_macd_hist=p_m_hist,
                    boll_val=boll_val,
                    vwap=sx_struct.get("vwap"),
                    ms_trend=int(sx_struct.get("ms_trend", 0)),
                    is_bos_call=bool(sx_struct.get("is_bos_call", False)),
                    is_choch_call=bool(sx_struct.get("is_choch_call", False)),
                    tested_ribbon=sx_tested_ribbon,
                    dist_to_res=float(sx_struct.get("dist_to_res", 999.0)),
                    atr=float(featured_df["atr"].iloc[i]) if "atr" in featured_df.columns else 0.0,
                    day_growth_pct=float(sx_struct.get("day_growth_pct", 0.0)),
                    upper_wick_ratio=float(sx_struct.get("upper_wick_ratio", 0.0)),
                    cvd_5=float(sx_struct.get("cvd_5", 0.0)),
                    is_bos_put=bool(sx_struct.get("is_bos_put", False)),
                    is_choch_put=bool(sx_struct.get("is_choch_put", False)),
                    tested_ribbon_put=sx_tested_ribbon_put,
                    dist_to_sup=float(sx_struct.get("dist_to_sup", 999.0)),
                    lower_wick_ratio=float(sx_struct.get("lower_wick_ratio", 0.0)),
                    ema_50=float(featured_df["ema50"].iloc[i]) if "ema50" in featured_df.columns else None,
                    ema_150=float(featured_df["ema150"].iloc[i]) if "ema150" in featured_df.columns else None,
                    adx_14=float(featured_df["adx_14"].iloc[i]) if "adx_14" in featured_df.columns else 20.0,
                )

                if sig_dir:
                    info = get_canonical_contract_info("SENSEX", last_c, sig_dir, dt_py, otm_steps=int(_SCFG.get("otm_steps", 2)))
                    prem, _ = estimate_option_premium("SENSEX", last_c, info["strike"], info["option_type"], dt_py)
                    prem = max(40.0, round(prem, 2))

                    entry_dt = dt_py + timedelta(minutes=1)
                    en_str = entry_dt.strftime("%Y-%m-%d %H:%M:%S")
                    _sl_pts = float(_SCFG["opt_sl_pts"])
                    _tgt_pts = float(_SCFG["opt_tgt_pts"])
                    _tr_trig = float(_SCFG.get("opt_trail_pts", 22.0))
                    _tr_lock = float(_SCFG.get("trail_lock_pts", 8.0))

                    # Single-pass real option tick replay at entry so position lock & 600s cooldown use real exit time
                    from trading_engine.backtest_engine.tick_replay import OptionTickReplayer
                    _replayer = getattr(cls, "_shared_tick_replayer", None)
                    if _replayer is None:
                        _replayer = OptionTickReplayer()
                        cls._shared_tick_replayer = _replayer
                    _tr = _replayer.replay_trade_on_ticks(
                        symbol="SENSEX",
                        contract=info["display_symbol"],
                        strike=float(info["strike"]),
                        opt_type=info["option_type"],
                        entry_dt_str=en_str,
                        sl_pts=_sl_pts,
                        tgt_pts=_tgt_pts,
                        trail_trig_pts=_tr_trig,
                        trail_lock_pts=_tr_lock,
                        timeout_minutes=None,
                    )
                    if _tr is not None:
                        _ep = float(_tr["entry_price"])
                        _xp = float(_tr["exit_price"])
                        _ex_dt = datetime.strptime(_tr["exit_time"][:19], "%Y-%m-%d %H:%M:%S")
                        _is_win = (_xp > _ep)
                        trades_list.append({
                            "entry_time": en_str,
                            "exit_time": _tr["exit_time"],
                            "ist_entry": entry_dt,
                            "ist_exit": _ex_dt,
                            "entry_idx": i,
                            "symbol": info["display_symbol"],
                            "strike": float(info["strike"]),
                            "direction": sig_dir,
                            "strategy": strat_name,
                            "entry_price": round(last_c, 2),
                            "spot_entry": last_c,
                            "exit_price": _xp,
                            "stop_loss": float(_tr.get("sl_price", max(5.0, _ep - _sl_pts))),
                            "target": float(_tr.get("target_price", _ep + _tgt_pts)),
                            "initial_sl_pts": _sl_pts,
                            "initial_stop_loss": round(max(5.0, _ep - _sl_pts), 2),
                            "initial_target": round(_ep + _tgt_pts, 2),
                            "quantity": 20,
                            "n_legs": 1,
                            "option_premium": _ep,
                            "transaction_costs": 0.0,
                            "pnl": round((_xp - _ep) * 20, 2),
                            "result": "WIN" if _is_win else "LOSS",
                            "exit_reason": _tr["exit_reason"],
                            "ml_score": round(score, 4),
                            "flow_score": round(sx_struct.get("buyer_pct", 50.0) / 100.0, 2),
                            "tech_score": 1.0,
                            "entry_snapshot": json.dumps({
                                "symbol": "SENSEX",
                                "hm": hm,
                                "spot_open": round(float(last_o), 2),
                                "spot_high": round(float(h), 2),
                                "spot_low": round(float(l), 2),
                                "spot_close": round(float(last_c), 2),
                                "day_open": round(float(day_open), 2),
                                "vwap": round(float(sx_struct.get("vwap") or 0.0), 2),
                                "ema_9": round(float(e9_val), 2),
                                "ema_20": round(float(e20_val), 2),
                                "ema_50": round(float(featured_df["ema50"].iloc[i]), 2) if "ema50" in featured_df.columns else None,
                                "rsi": round(float(rsi_val), 2),
                                "adx_14": round(float(featured_df["adx_14"].iloc[i]), 2) if "adx_14" in featured_df.columns else 20.0,
                                "macd_hist": round(float(m_hist), 3),
                                "prev_macd_hist": round(float(p_m_hist), 3),
                                "atr": round(float(atr_14.iloc[i]), 2),
                                "eff_atr": round(max(float(atr_14.iloc[i]) if float(atr_14.iloc[i]) > 0 else 0.0, max(20.0, float(last_c) * 0.0015)), 2),
                                "body_pct": round(((float(last_c) - float(last_o)) if sig_dir == "CALL" else (float(last_o) - float(last_c))) / max(1e-6, float(h) - float(l)) * 100.0, 1),
                                "nearest_sup": round(float(sx_struct.get("nearest_sup", 0.0)), 2),
                                "nearest_res": round(float(sx_struct.get("nearest_res", 0.0)), 2),
                                "dyn_sup": sx_struct.get("dyn_sup"),
                                "dyn_res": sx_struct.get("dyn_res"),
                                "slope_sup": sx_struct.get("slope_sup", 0.0),
                                "slope_res": sx_struct.get("slope_res", 0.0),
                                "sr_gap": round(float(sx_struct.get("dist_to_res", 0.0)) + float(sx_struct.get("dist_to_sup", 0.0)), 2),
                                "dist_to_sup": round(float(sx_struct.get("dist_to_sup", 0.0)), 2),
                                "dist_to_res": round(float(sx_struct.get("dist_to_res", 0.0)), 2),
                                "ms_trend": int(sx_struct.get("ms_trend", 0)),
                                "is_bos_call": bool(sx_struct.get("is_bos_call", False)),
                                "is_bos_put": bool(sx_struct.get("is_bos_put", False)),
                                "is_choch_call": bool(sx_struct.get("is_choch_call", False)),
                                "is_choch_put": bool(sx_struct.get("is_choch_put", False)),
                                "p_chop": round(float(p_chop_val), 4),
                                "p_bull": round(float(p_bull_val), 4),
                                "p_bear": round(float(p_bear_val), 4),
                                "dom_bull": round(float(_dom_b), 4),
                                "dom_bear": round(float(_dom_p), 4),
                                "ml_score": round(float(score), 4),
                                "day_growth_pct": round(float(sx_struct.get("day_growth_pct", 0.0)), 3),
                                "upper_wick_ratio": round(float(sx_struct.get("upper_wick_ratio", 0.0)), 2),
                                "lower_wick_ratio": round(float(sx_struct.get("lower_wick_ratio", 0.0)), 2),
                                "cvd_5": round(float(sx_struct.get("cvd_5", 0.0)), 1),
                                "buyer_pct": round(float(sx_struct.get("buyer_pct", 50.0)), 1),
                                "seller_pct": round(float(sx_struct.get("seller_pct", 50.0)), 1),
                                "poc_price": round(float(sx_struct.get("poc_price", 0.0)), 2),
                                "vah_price": round(float(sx_struct.get("vah_price", 0.0)), 2),
                                "val_price": round(float(sx_struct.get("val_price", 0.0)), 2),
                                "tested_ribbon": bool(sx_tested_ribbon),
                                "tested_ribbon_put": bool(sx_tested_ribbon_put),
                            }),
                            "final_score": round(score, 4),
                            "trade_date": d_str,
                            "trailed": ("Trailing" in str(_tr["exit_reason"])),
                            "tick_replayed": True,
                        })
                        try:
                            from trading_engine.quant_core.costs import CostCalculator
                            _sx_chg = CostCalculator.calculate_charges(
                                entry_price=float(_ep), exit_price=float(_xp),
                                units=20, lots=1, lot_size=20,
                                symbol="SENSEX", exchange="BSE", is_option=True,
                            ).total
                        except Exception:
                            _sx_chg = 0.0
                        _sx_net_win = (((_xp - _ep) * 20) - _sx_chg) > 0
                        if _sx_net_win:
                            consec_losses = 0
                        else:
                            consec_losses += 1
                        ex_min_idx = int((_ex_dt - entry_dt).total_seconds() // 60)
                        last_exit_idx = i + max(1, ex_min_idx)
                        last_exit_dt = _ex_dt
                        day_trade_cnt += 1
                        continue

                    active_trade = {
                        "entry_time": en_str,
                        "exit_time": None,
                        "ist_entry": entry_dt,
                        "ist_exit": None,
                        "entry_idx": i,
                        "symbol": info["display_symbol"],
                        "strike": float(info["strike"]),
                        "option_type": info["option_type"],
                        "sl": round(max(5.0, prem - float(_SCFG["opt_sl_pts"])), 2),
                        "peak_price": prem,
                        "trailing_stage": 0,
                        "trail_active": False,
                        "direction": sig_dir,
                        "strategy": strat_name,
                        "entry_price": round(last_c, 2),
                        "spot_entry": last_c,
                        "exit_price": 0.0,
                        "stop_loss": round(max(5.0, prem - float(_SCFG["opt_sl_pts"])), 2),
                        "target": round(prem + float(_SCFG["opt_tgt_pts"]), 2),
                        "quantity": 20,
                        "n_legs": 1,
                        "option_premium": prem,
                        "transaction_costs": 0.0,
                        "pnl": 0.0,
                        "result": "",
                        "ml_score": round(score, 4),
                        "flow_score": 0.5,
                        "tech_score": 1.0,
                        "final_score": round(score, 4),
                        "trail_active": False,
                    }

            if trades_list:
                _res_df = pd.DataFrame(trades_list)
                if "tick_replayed" not in _res_df.columns:
                    _res_df["tick_replayed"] = False
                return _res_df
            return pd.DataFrame()
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"Error in _simulate_sensex_period: {e}", exc_info=True)
            return pd.DataFrame()

    @classmethod
    def _run_sensex_backtest(cls, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Executes institutional BSE SENSEX backtest with walk-forward XGBoost Macro Model,
        dynamic position sizing (7% compounding mode), statutory fee calculation,
        and high-resolution TradingView chart series.
        """
        date_from = str(params.get("dateFrom") or params.get("startDate") or "2026-05-04").strip()[:10]
        date_to = str(params.get("dateTo") or params.get("endDate") or "2026-11-16").strip()[:10]
        capital = float(params.get("capital") or 20000.0)
        sizing_mode = str(params.get("sizingMode") or params.get("sizing_mode") or "compounding_7pct").strip()

        from trading_engine.core.sync_switches import load_sync_switches
        _def_max_t = int(load_sync_switches().get("r04_unified_max_trades_per_day", 0))
        raw_max_trades = params.get("maxTradesPerDay", params.get("max_trades_per_day", _def_max_t))
        try:
            max_trades_day = int(raw_max_trades) if raw_max_trades is not None and str(raw_max_trades).lower() not in ("0", "all", "none", "uncapped") else 0
        except Exception:
            max_trades_day = 4

        risk_rules = cls._load_risk_and_segment_rules(params, segment_key="index")
        blocked_intervals = risk_rules["blocked_intervals"]

        from trading_engine.core.trading_rules import resolve_recompute_signals
        recompute_signals = resolve_recompute_signals(params)

        base_params = {
            "symbol": "SENSEX",
            "strategy": "🤖 Dual XGBoost + Macro (BSE Sensex Macro)",
            "dateFrom": date_from,
            "dateTo": date_to,
            "capital": capital,
            "sizingMode": sizing_mode,
            "maxTradesPerDay": max_trades_day,
            "tradingWindow": "09:20 to 15:25 IST (7% Compounding | Weekly Friday Expiry)",
            "recomputeSignals": recompute_signals,
        }

        generated_csv_name = None
        target_csv = cls._resolve_cached_csv("SENSEX", BENCHMARK_SENSEX_CANDIDATES, date_from, date_to)

        if recompute_signals or not target_csv:
            sim_df = cls._simulate_sensex_period(
                date_from, date_to,
                max_trades_day=max_trades_day,
                blocked_intervals=blocked_intervals
            )
            df = cls._apply_option_tick_replay_df(sim_df, "SENSEX") if not sim_df.empty else sim_df
            LOCAL_BENCHMARK_DIR.mkdir(parents=True, exist_ok=True)
            timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")
            clean_from = date_from.replace("-", "")
            clean_to = date_to.replace("-", "")
            generated_csv_name = f"SENSEX_dynamic_{clean_from}_{clean_to}_{timestamp_str}_trades.csv"
            out_path = LOCAL_BENCHMARK_DIR / generated_csv_name

            export_cols = [
                "entry_time", "exit_time", "symbol", "direction", "strategy",
                "entry_price", "exit_price", "stop_loss", "target", "quantity",
                "n_legs", "option_premium", "transaction_costs", "pnl", "result",
                "ml_score", "flow_score", "tech_score", "final_score", "exit_reason", "tick_replayed"
            ]
            if df is None or df.empty:
                pd.DataFrame(columns=export_cols).to_csv(out_path, index=False)
                res = ScorecardGenerator.generate([], [], capital, base_params)
                res["spotCandles"] = []
                res["generated_csv"] = generated_csv_name
                return res
            save_cols = [c for c in export_cols if c in df.columns]
            df[save_cols].to_csv(out_path, index=False)
        else:
            df = pd.read_csv(target_csv)
            if df is None or df.empty:
                res = ScorecardGenerator.generate([], [], capital, base_params)
                res["spotCandles"] = []
                return res

        # Parse timestamps
        en_times = pd.to_datetime(df["entry_time"])
        if en_times.dt.tz is not None:
            df["ist_entry"] = en_times.dt.tz_convert("Asia/Kolkata")
            df["ist_exit"] = pd.to_datetime(df["exit_time"]).dt.tz_convert("Asia/Kolkata")
        else:
            df["ist_entry"] = en_times
            df["ist_exit"] = pd.to_datetime(df["exit_time"])

        df["trade_date"] = df["ist_entry"].dt.strftime("%Y-%m-%d")

        # Filter by requested date range
        mask = (df["trade_date"] >= date_from) & (df["trade_date"] <= date_to)
        df_filtered = df[mask].copy().reset_index(drop=True)

        trades: List[TradeRecord] = []
        equity_curve: List[Dict[str, Any]] = [{
            "time": f"{date_from} 09:15",
            "balance": round(capital, 2),
            "pnl": 0.0,
            "trade_id": "INIT"
        }]

        cur_bal = capital
        lot_size = get_lot_size("SENSEX")
        is_full_period = (date_from <= "2026-05-04" and date_to >= "2026-11-16")
        bench_init_cap = 20000.0
        daily_trades_count: Dict[str, int] = {}
        cur_loss_day: Optional[str] = None
        consec_losses = 0
        blocked_until_dt: Optional[datetime] = None
        day_stopped = False

        for idx, r in df_filtered.iterrows():
            en_dt = r["ist_entry"]
            ex_dt = r["ist_exit"]
            date_str = r["trade_date"]
            if cur_loss_day != date_str:
                cur_loss_day = date_str
                consec_losses = 0
                blocked_until_dt = None
                day_stopped = False

            if day_stopped:
                continue
            if blocked_until_dt is not None and en_dt < blocked_until_dt:
                continue

            day_str = en_dt.strftime("%A")
            en_time_str = en_dt.strftime("%H:%M:%S")
            ex_time_str = ex_dt.strftime("%H:%M:%S")
            en_hm = en_time_str[:5]

            # Blocked time intervals
            if any(start_t <= en_hm < end_t for start_t, end_t in blocked_intervals):
                continue

            # Max trades per day
            if max_trades_day > 0 and daily_trades_count.get(date_str, 0) >= max_trades_day:
                continue

            prem = float(r["option_premium"])
            ex_prem = float(r["exit_price"])
            pts = round(ex_prem - prem, 2)
            cost_1_lot = prem * lot_size

            # Affordability check
            max_affordable_lots = int(cur_bal // cost_1_lot) if cost_1_lot > 0 else 0
            if max_affordable_lots < 1:
                continue

            # Position Sizing
            if sizing_mode == "fixed_1":
                lots = 1
            elif sizing_mode == "conservative":
                if cur_bal < 50000:
                    desired = 1
                elif cur_bal < 100000:
                    desired = 3
                elif cur_bal < 200000:
                    desired = 6
                elif cur_bal < 500000:
                    desired = 12
                else:
                    desired = 20
                lots = max(1, min(desired, max_affordable_lots))
            elif sizing_mode == "compounding_4pct":
                risk_pt = max(5.0, abs(prem - float(r.get("stop_loss", prem - 22.0))))
                risk_per_lot = risk_pt * lot_size
                desired = int((cur_bal * 0.04) // risk_per_lot)
                lots = max(1, min(max_affordable_lots, min(250, max(1, desired))))
            else:
                # Default: compounding_7pct
                if is_full_period and abs(capital - bench_init_cap) < 1.0:
                    lots = max(1, int(r["quantity"]) // lot_size)
                else:
                    risk_pt = max(5.0, abs(prem - float(r.get("stop_loss", prem - 22.0))))
                    risk_per_lot = risk_pt * lot_size
                    desired = UnifiedAITraderStrategy.calculate_lots(cur_bal, risk_rules["risk_frac"], risk_per_lot, max_lots=get_max_lots("SENSEX"))
                    lots = max(1, min(max_affordable_lots, desired))

            lots = min(lots, max_affordable_lots)
            if lots <= 0:
                continue
            qty = lots * lot_size

            # PnL & Commission (always apply real CostCalculator charges for parity with Paper/Live)
            chg_obj = CostCalculator.calculate_charges(
                entry_price=prem, exit_price=ex_prem, units=qty, is_option=True,
                symbol="SENSEX", lots=lots, lot_size=lot_size,
            )
            commission = round(float(chg_obj.total), 2)
            gross = round(pts * qty, 2)
            net = round(gross - commission, 2)

            cur_bal = round(cur_bal + net, 2)
            consec_losses, blocked_until_dt, day_stopped = cls._advance_loss_safeguard(
                net, ex_dt, consec_losses,
                risk_rules["max_consec"], risk_rules["cooldown_mins"], risk_rules["pause_mins"],
            )
            roi = (net / (prem * qty) * 100.0) if (prem * qty) > 0 else 0.0

            is_win = (r["result"] == "WIN") or (net > 0)
            exit_reason_str = "Target Hit" if is_win else "Stop Loss Hit"

            is_call = (str(r["direction"]).upper() == "CALL")
            side_str = "BULLISH" if is_call else "BEARISH"
            opt_type = "CE" if is_call else "PE"

            strat_raw = str(r.get("strategy", "")).strip()
            if strat_raw and strat_raw.lower() != "none":
                strat_display = strat_raw
            elif "trap" in strat_raw.lower() or "brr" in strat_raw.lower():
                strat_display = "BRR-01 Bear-Trap (CALL)"
            elif "btc" in strat_raw.lower() or "bull-trend" in strat_raw.lower():
                strat_display = "BTC-01 Bull-Trend (CALL)"
            else:
                strat_display = "Bearish Momentum (PUT)"

            # Parse strike from symbol
            sym_str = str(r["symbol"])
            strike_match = re.search(r"(\d{5})(CE|PE)", sym_str)
            strike_val = float(strike_match.group(1)) if strike_match else round(float(r["entry_price"]), -2)

            tr_rec = TradeRecord(
                id=f"SX_{idx+1:04d}",
                date=date_str,
                day=day_str,
                symbol="SENSEX",
                contract_symbol=sym_str,
                side=side_str,
                action="BUY_OPTION",
                option_type=opt_type,
                strike=strike_val,
                indicator=strat_display,
                probability=f"{int(float(r.get('final_score', 0.72)) * 100)}%",
                entry_time=en_time_str,
                entry_rate=prem,
                exit_time=ex_time_str,
                exit_rate=ex_prem,
                exit_reason=exit_reason_str,
                points=pts,
                gross_pnl=gross,
                charges=commission,
                net_pnl=net,
                roi_pct=round(roi, 2),
                lots=lots,
                units=qty,
                metadata={
                    "underlying_entry": float(r["entry_price"]),
                    "option_premium": prem,
                    "exit_option": ex_prem,
                    "target": float(r["target"]),
                    "stop_loss": float(r["stop_loss"]),
                    "target_px": round(float(r["target"]), 2),
                    "sl_px": round(float(r["stop_loss"]), 2),
                    "final_score": float(r.get("final_score", 0.72)),
                    "ml_score": float(r.get("ml_score", 0.70)),
                    "strategy": strat_display,
                    "entry_snapshot": _parse_entry_snapshot(r.get("entry_snapshot")),
                    "segment": "BSE Equity Derivatives",
                    "n_legs": 1
                }
            )
            trades.append(tr_rec)
            equity_curve.append({
                "time": f"{date_str} {en_hm}",
                "balance": cur_bal,
                "pnl": net,
                "trade_id": tr_rec.id
            })
            daily_trades_count[date_str] = daily_trades_count.get(date_str, 0) + 1

        scorecard = ScorecardGenerator.generate(
            trades=trades,
            equity_curve=equity_curve,
            initial_capital=capital,
            parameters=base_params
        )

        scorecard["generated_csv"] = generated_csv_name
        scorecard["is_recomputed"] = recompute_signals
        if "summary" in scorecard and isinstance(scorecard["summary"], dict):
            scorecard["summary"]["generated_csv"] = generated_csv_name
            scorecard["summary"]["is_recomputed"] = recompute_signals

        # Attach high-resolution spot candles
        candles_df = cls.load_sensex_candles(date_from, date_to, warmup_days=1)
        if not candles_df.empty:
            df_vis = candles_df[(candles_df["dt"] >= f"{date_from} 09:15:00") & (candles_df["dt"] <= f"{date_to} 15:30:00")]
            if len(df_vis) > 1875:
                df_vis = df_vis.iloc[-1875:]
            scorecard["spotCandles"] = [
                {
                    "time": str(r["datetime"])[:16],
                    "open": float(r["open"]),
                    "high": float(r["high"]),
                    "low": float(r["low"]),
                    "close": float(r["close"]),
                    "volume": float(r["volume"])
                }
                for _, r in df_vis.iterrows()
            ]
        else:
            scorecard["spotCandles"] = []

        return scorecard

    @classmethod
    def _simulate_banknifty_period(
        cls,
        sim_start: str,
        sim_end: str,
        max_trades_day: int = 4,
        blocked_intervals: Optional[List[Tuple[str, str]]] = None
    ) -> pd.DataFrame:
        """
        Dynamically executes walk-forward setups on BANKNIFTY spot candles
        using UnifiedAITraderStrategy (SSOT) with balanced CALL/PUT setups:
          1. BRR-01 Bear-Trap Reversal (CALL)
          2. BTC-01 Bull-Trend Continuation (CALL)
          3. Bearish Momentum Breakdown (PUT)
        Includes dynamic breakeven trailing stop loss and circuit breaker protection.
        """
        try:
            from trading_engine.quant_core.option_pricing import get_canonical_contract_info, estimate_option_premium
            from trading_engine.backtest_engine.feeder import BacktestFeeder

            # Warm-up 7 days before sim_start
            warmup_start = (pd.to_datetime(sim_start) - pd.Timedelta(days=7)).strftime("%Y-%m-%d")
            feeder = BacktestFeeder()
            spot_df = feeder.load_spot_candles("BANKNIFTY", warmup_start, sim_end)
            if spot_df.empty or len(spot_df) < 30:
                return pd.DataFrame()

            spot_df = spot_df.copy()
            ts_series = pd.to_datetime(spot_df["timestamp"] if "timestamp" in spot_df.columns else spot_df["time"])
            if ts_series.dt.tz is not None:
                spot_df["ist_time"] = ts_series.dt.tz_convert("Asia/Kolkata")
            else:
                spot_df["ist_time"] = ts_series

            spot_df["date_str"] = spot_df["ist_time"].dt.strftime("%Y-%m-%d")
            spot_df["hm_str"] = spot_df["ist_time"].dt.strftime("%H:%M")

            # Canonical indicators from SSOT
            spot_df = UnifiedAITraderStrategy.prepare_banknifty_indicator_frame(spot_df)
            closes = spot_df["close"]
            highs = spot_df["high"]
            lows = spot_df["low"]
            opens = spot_df["open"]

            ema_9 = spot_df["ema9"]
            ema_20 = spot_df["ema20"]
            ema_50 = spot_df["ema50"]
            ema_150 = spot_df["ema150"]
            adx_14_s = spot_df["adx_14"]
            sma_20 = spot_df["sma20"]
            boll_p = spot_df["boll_p"]
            macd_hist = spot_df["macd_hist"]
            prev_macd_hist = spot_df["prev_macd_hist"]
            atr_14 = spot_df["atr_14"]
            rsi_1m = spot_df["rsi"]
            tested_ribbon_s = spot_df["tested_ribbon"]
            tested_ribbon_put_s = spot_df["tested_ribbon_put"]
            rolling_low_10_s = spot_df["rolling_low_10"]
            rolling_low_5_s = spot_df["rolling_low_5"]
            prev_closes = closes.shift(1).fillna(closes)

            # Precompute Dual XGBoost ML probabilities once for the full series (vs 3,460x per-bar calls)
            _strategy_inst = UnifiedAITraderStrategy.get_instance()
            _ml_prob_calls = [None] * len(spot_df)
            _ml_prob_puts = [None] * len(spot_df)
            if _strategy_inst.nifty_model is not None and len(spot_df) >= 20:
                try:
                    from trading_engine.quant_core.strategies.nifty_features import compute_nifty_features
                    _feat_df = compute_nifty_features(spot_df, fut_df=None, relative_strike=0)
                    _feat_cols = getattr(_strategy_inst, "nifty_features", None)
                    _X_all = _feat_df[_feat_cols] if _feat_cols and set(_feat_cols).issubset(_feat_df.columns) else _feat_df
                    _probas_all = _strategy_inst.nifty_model.predict_proba(_X_all)
                    for _idx_p, _pb in enumerate(_probas_all):
                        if len(_pb) > 1:
                            _ml_prob_puts[_idx_p] = float(_pb[0])
                            _ml_prob_calls[_idx_p] = float(_pb[1])
                        else:
                            _ml_prob_calls[_idx_p] = float(_pb[0])
                            _ml_prob_puts[_idx_p] = 1.0 - float(_pb[0])
                except Exception:
                    pass

            trades_list: List[Dict[str, Any]] = []
            active_trade: Optional[Dict[str, Any]] = None
            day_trade_cnt = 0
            consec_losses = 0
            last_day = ""
            last_exit_idx = -999
            last_exit_dt: Optional[datetime] = None
            day_open = 0.0

            for i in range(25, len(spot_df)):
                row = spot_df.iloc[i]
                d_str = row["date_str"]
                hm = row["hm_str"]
                dt_py = row["ist_time"].to_pydatetime() if hasattr(row["ist_time"], "to_pydatetime") else row["ist_time"]

                if d_str < sim_start:
                    continue

                if d_str != last_day:
                    last_day = d_str
                    day_trade_cnt = 0
                    consec_losses = 0
                    active_trade = None
                    last_exit_idx = -999
                    last_exit_dt = None
                    day_open = float(opens.iloc[i])

                c = float(closes.iloc[i])
                h = float(highs.iloc[i])
                l = float(lows.iloc[i])

                # Manage active trade via UnifiedAITraderStrategy SSOT
                if active_trade:
                    at = active_trade
                    should_exit, exit_px, exit_reason, new_trailed = UnifiedAITraderStrategy.evaluate_banknifty_position_exit(
                        direction=at["direction"],
                        spot_entry=at["spot_entry"],
                        spot_tgt=at["spot_tgt"],
                        spot_sl=at["spot_sl"],
                        atr=at["atr"],
                        high_px=h,
                        low_px=l,
                        close_px=c,
                        option_premium=at["option_premium"],
                        bars_held=i - at["entry_idx"],
                        hm=hm,
                        trailed=at.get("trailed", False),
                    )
                    at["trailed"] = new_trailed
                    if should_exit:
                        is_win = (exit_px > at["option_premium"])
                        at["ist_exit"] = dt_py
                        at["exit_time"] = dt_py.strftime("%Y-%m-%d %H:%M:%S")
                        at["exit_price"] = exit_px
                        at["exit_reason"] = exit_reason
                        at["result"] = "WIN" if is_win else "LOSS"
                        at["pnl"] = round((exit_px - at["option_premium"]) * at["quantity"], 2)
                        trades_list.append(at)

                        if is_win:
                            consec_losses = 0
                        else:
                            consec_losses += 1

                        active_trade = None
                        last_exit_idx = i
                        last_exit_dt = dt_py
                        day_trade_cnt += 1
                    continue

                if not ("10:05" <= hm <= "14:15"):
                    continue
                if max_trades_day > 0 and day_trade_cnt >= max_trades_day:
                    continue
                from trading_engine.core.sync_switches import is_switch_enabled
                _bn_stop = 3 if is_switch_enabled("s04_banknifty_unified_routing", True) else 2
                if consec_losses >= _bn_stop:
                    continue
                if blocked_intervals and any(start_t <= hm < end_t for start_t, end_t in blocked_intervals):
                    continue
                if (i - last_exit_idx) < 10:
                    continue

                last_c = c
                last_o = float(opens.iloc[i])
                rsi_val = float(rsi_1m.iloc[i])
                boll_val = float(boll_p.iloc[i])
                m_hist = float(macd_hist.iloc[i])
                p_m_hist = float(prev_macd_hist.iloc[i])

                e9_val = float(ema_9.iloc[i])
                e20_val = float(ema_20.iloc[i])
                e50_val = float(ema_50.iloc[i])
                s20_val = float(sma_20.iloc[i])

                tested_ribbon = float(lows.iloc[max(0, i-2):i+1].min()) <= e9_val * 1.001

                sig_dir, score, strat_name = UnifiedAITraderStrategy.evaluate_banknifty_bar_decision(
                    last_c=last_c,
                    last_o=last_o,
                    last_h=h,
                    last_l=l,
                    prev_c=float(closes.iloc[i-1]),
                    day_open=day_open,
                    rsi_val=rsi_val,
                    boll_val=boll_val,
                    macd_hist=m_hist,
                    prev_macd_hist=p_m_hist,
                    ema_9=e9_val,
                    ema_20=e20_val,
                    ema_50=e50_val,
                    sma_20=s20_val,
                    tested_ribbon=tested_ribbon,
                )

                if sig_dir:
                    atr = float(atr_14.iloc[i])
                    from trading_engine.core.sync_switches import is_switch_enabled
                    if is_switch_enabled("s04_banknifty_unified_routing", True):
                        _plan = UnifiedAITraderStrategy.build_banknifty_entry_plan(
                            spot_price=last_c,
                            direction=sig_dir,
                            now=dt_py + timedelta(minutes=1),
                            available_margin=capital,
                            require_real_data=False,
                            use_live_bus=False,
                        )
                        disp_sym = _plan.get("contract_symbol") or get_canonical_contract_info("BANKNIFTY", last_c, sig_dir, dt_py)["display_symbol"]
                        prem = float(_plan.get("est_prem") or 35.0)
                    else:
                        info = get_canonical_contract_info("BANKNIFTY", last_c, sig_dir, dt_py)
                        disp_sym = info["display_symbol"]
                        prem, _ = estimate_option_premium("BANKNIFTY", last_c, info["strike"], info["option_type"], dt_py)
                        prem = max(35.0, round(prem, 2))

                    entry_dt = dt_py + timedelta(minutes=1)
                    active_trade = {
                        "entry_time": entry_dt.strftime("%Y-%m-%d %H:%M:%S"),
                        "exit_time": None,
                        "ist_entry": entry_dt,
                        "ist_exit": None,
                        "entry_idx": i,
                        "symbol": disp_sym,
                        "direction": sig_dir,
                        "strategy": strat_name,
                        "entry_price": round(last_c, 2),
                        "spot_entry": last_c,
                        "spot_tgt": round(last_c + (2.5 * atr) if sig_dir == "CALL" else last_c - (2.5 * atr), 2),
                        "spot_sl": round(last_c - (1.5 * atr) if sig_dir == "CALL" else last_c + (1.5 * atr), 2),
                        "exit_price": 0.0,
                        "stop_loss": round(max(5.0, prem - 25.0), 2),
                        "target": round(prem + 50.0, 2),
                        "quantity": 15,
                        "n_legs": 1,
                        "option_premium": prem,
                        "transaction_costs": 0.0,
                        "pnl": 0.0,
                        "result": "",
                        "ml_score": round(score, 4),
                        "flow_score": 0.5,
                        "tech_score": 1.0,
                        "final_score": round(score, 4),
                        "atr": atr,
                        "trailed": False,
                    }

            if trades_list:
                _res_df = pd.DataFrame(trades_list)
                if "tick_replayed" not in _res_df.columns:
                    _res_df["tick_replayed"] = False
                return _res_df
            return pd.DataFrame()
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"Error in _simulate_sensex_period: {e}", exc_info=True)
            return pd.DataFrame()

    @classmethod
    def _run_banknifty_backtest(cls, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Executes institutional NSE BANKNIFTY backtest with walk-forward Dual Trap & Trend Continuation,
        dynamic position sizing (7% compounding mode), statutory fee calculation,
        and high-resolution TradingView chart series.
        """
        date_from = str(params.get("dateFrom") or params.get("startDate") or "2026-10-01").strip()[:10]
        date_to = str(params.get("dateTo") or params.get("endDate") or "2026-10-15").strip()[:10]
        capital = float(params.get("capital") or 50000.0)
        sizing_mode = str(params.get("sizingMode") or params.get("sizing_mode") or "compounding_7pct").strip()

        from trading_engine.core.sync_switches import load_sync_switches
        _def_max_t = int(load_sync_switches().get("r04_unified_max_trades_per_day", 0))
        raw_max_trades = params.get("maxTradesPerDay", params.get("max_trades_per_day", _def_max_t))
        try:
            max_trades_day = int(raw_max_trades) if raw_max_trades is not None and str(raw_max_trades).lower() not in ("0", "all", "none", "uncapped") else 0
        except Exception:
            max_trades_day = 4

        risk_rules = cls._load_risk_and_segment_rules(params, segment_key="index")
        blocked_intervals = risk_rules["blocked_intervals"]

        from trading_engine.core.trading_rules import resolve_recompute_signals
        recompute_signals = resolve_recompute_signals(params)

        base_params = {
            "symbol": "BANKNIFTY",
            "strategy": "🤖 Dual XGBoost + Macro (BANKNIFTY Balanced)",
            "dateFrom": date_from,
            "dateTo": date_to,
            "capital": capital,
            "sizingMode": sizing_mode,
            "maxTradesPerDay": max_trades_day,
            "tradingWindow": "10:05 to 15:15 IST (7% Compounding | Weekly Expiry)",
            "recomputeSignals": recompute_signals,
        }

        generated_csv_name = None
        target_csv = cls._resolve_cached_csv("BANKNIFTY", BENCHMARK_BANKNIFTY_CANDIDATES, date_from, date_to)

        if recompute_signals or not target_csv:
            sim_df = cls._simulate_banknifty_period(
                date_from, date_to,
                max_trades_day=max_trades_day,
                blocked_intervals=blocked_intervals
            )
            if sim_df.empty:
                res = ScorecardGenerator.generate([], [], capital, base_params)
                res["spotCandles"] = []
                return res

            df = sim_df
            LOCAL_BENCHMARK_DIR.mkdir(parents=True, exist_ok=True)
            timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")
            clean_from = date_from.replace("-", "")
            clean_to = date_to.replace("-", "")
            generated_csv_name = f"BANKNIFTY_dynamic_{clean_from}_{clean_to}_{timestamp_str}_trades.csv"
            out_path = LOCAL_BENCHMARK_DIR / generated_csv_name

            export_cols = [
                "entry_time", "exit_time", "symbol", "direction", "strategy",
                "entry_price", "exit_price", "stop_loss", "target", "quantity",
                "n_legs", "option_premium", "transaction_costs", "pnl", "result",
                "ml_score", "flow_score", "tech_score", "final_score"
            ]
            save_cols = [c for c in export_cols if c in df.columns]
            df[save_cols].to_csv(out_path, index=False)
        else:
            df = pd.read_csv(target_csv)

        # Parse timestamps
        en_times = pd.to_datetime(df["entry_time"])
        if en_times.dt.tz is not None:
            df["ist_entry"] = en_times.dt.tz_convert("Asia/Kolkata")
            df["ist_exit"] = pd.to_datetime(df["exit_time"]).dt.tz_convert("Asia/Kolkata")
        else:
            df["ist_entry"] = en_times
            df["ist_exit"] = pd.to_datetime(df["exit_time"])

        df["trade_date"] = df["ist_entry"].dt.strftime("%Y-%m-%d")

        mask = (df["trade_date"] >= date_from) & (df["trade_date"] <= date_to)
        df_filtered = df[mask].copy().reset_index(drop=True)

        trades: List[TradeRecord] = []
        equity_curve: List[Dict[str, Any]] = [{
            "time": f"{date_from} 09:15",
            "balance": round(capital, 2),
            "pnl": 0.0,
            "trade_id": "INIT"
        }]

        cur_bal = capital
        lot_size = get_lot_size("BANKNIFTY")
        daily_trades_count: Dict[str, int] = {}
        cur_loss_day: Optional[str] = None
        consec_losses = 0
        blocked_until_dt: Optional[datetime] = None
        day_stopped = False

        for idx, r in df_filtered.iterrows():
            en_dt = r["ist_entry"]
            ex_dt = r["ist_exit"]
            date_str = r["trade_date"]
            if cur_loss_day != date_str:
                cur_loss_day = date_str
                consec_losses = 0
                blocked_until_dt = None
                day_stopped = False

            if day_stopped:
                continue
            if blocked_until_dt is not None and en_dt < blocked_until_dt:
                continue

            day_str = en_dt.strftime("%A")
            en_time_str = en_dt.strftime("%H:%M:%S")
            ex_time_str = ex_dt.strftime("%H:%M:%S")
            en_hm = en_time_str[:5]

            if any(start_t <= en_hm < end_t for start_t, end_t in blocked_intervals):
                continue

            if max_trades_day > 0 and daily_trades_count.get(date_str, 0) >= max_trades_day:
                continue

            prem = float(r["option_premium"])
            ex_prem = float(r["exit_price"])
            pts = round(ex_prem - prem, 2)
            cost_1_lot = prem * lot_size

            max_affordable_lots = int(cur_bal // cost_1_lot) if cost_1_lot > 0 else 0
            if max_affordable_lots < 1:
                continue

            if sizing_mode == "fixed_1":
                lots = 1
            elif sizing_mode == "conservative":
                if cur_bal < 50000:
                    desired = 1
                elif cur_bal < 100000:
                    desired = 3
                elif cur_bal < 200000:
                    desired = 6
                elif cur_bal < 500000:
                    desired = 12
                else:
                    desired = 20
                lots = max(1, min(desired, max_affordable_lots))
            elif sizing_mode == "compounding_4pct":
                risk_pt = max(5.0, abs(prem - float(r.get("stop_loss", prem - 25.0))))
                risk_per_lot = risk_pt * lot_size
                desired = int((cur_bal * 0.04) // risk_per_lot)
                lots = max(1, min(max_affordable_lots, min(300, max(1, desired))))
            else:
                risk_pt = max(5.0, abs(prem - float(r.get("stop_loss", prem - 25.0))))
                risk_per_lot = risk_pt * lot_size
                desired = UnifiedAITraderStrategy.calculate_lots(cur_bal, risk_rules["risk_frac"], risk_per_lot, max_lots=get_max_lots("BANKNIFTY"))
                lots = max(1, min(max_affordable_lots, desired))

            lots = min(lots, max_affordable_lots)
            if lots <= 0:
                continue
            qty = lots * lot_size

            chg_obj = CostCalculator.calculate_charges(
                entry_price=prem, exit_price=ex_prem, units=qty, is_option=True,
                symbol="BANKNIFTY", lots=lots, lot_size=lot_size,
            )
            commission = round(float(chg_obj.total), 2)
            gross = round(pts * qty, 2)
            net = round(gross - commission, 2)

            cur_bal = round(cur_bal + net, 2)
            consec_losses, blocked_until_dt, day_stopped = cls._advance_loss_safeguard(
                net, ex_dt, consec_losses,
                risk_rules["max_consec"], risk_rules["cooldown_mins"], risk_rules["pause_mins"],
            )
            roi = (net / (prem * qty) * 100.0) if (prem * qty) > 0 else 0.0

            is_win = (r["result"] == "WIN") or (net > 0)
            exit_reason_str = "Target Hit" if is_win else "Stop Loss Hit"

            strat_raw = str(r.get("strategy", ""))
            if "trap" in strat_raw.lower() or "brr" in strat_raw.lower():
                strat_display = "BRR-01 Bear-Trap (CALL)"
            elif "btc" in strat_raw.lower() or "bull-trend" in strat_raw.lower() or "continuation" in strat_raw.lower():
                strat_display = "BTC-01 Bull-Trend (CALL)"
            else:
                strat_display = "Bearish Momentum (PUT)"

            is_call = (str(r["direction"]).upper() == "CALL")
            side_str = "BULLISH" if is_call else "BEARISH"
            opt_type = "CE" if is_call else "PE"

            sym_str = str(r["symbol"])
            strike_match = re.search(r"(\d{5})(CE|PE)", sym_str)
            strike_val = float(strike_match.group(1)) if strike_match else round(float(r["entry_price"]), -2)

            tr_rec = TradeRecord(
                id=f"BN_{idx+1:04d}",
                date=date_str,
                day=day_str,
                symbol="BANKNIFTY",
                contract_symbol=sym_str,
                side=side_str,
                action="BUY_CE" if is_call else "BUY_PE",
                option_type=opt_type,
                strike=strike_val,
                indicator=strat_display,
                probability=f"{int(float(r.get('final_score', 0.72)) * 100)}%",
                entry_time=en_time_str,
                entry_rate=prem,
                exit_time=ex_time_str,
                exit_rate=ex_prem,
                exit_reason=exit_reason_str,
                points=pts,
                gross_pnl=gross,
                charges=commission,
                net_pnl=net,
                roi_pct=round(roi, 2),
                lots=lots,
                units=qty,
                metadata={
                    "underlying_entry": float(r["entry_price"]),
                    "option_premium": prem,
                    "exit_option": ex_prem,
                    "target": float(r["target"]),
                    "stop_loss": float(r["stop_loss"]),
                    "target_px": round(float(r["target"]), 2),
                    "sl_px": round(float(r["stop_loss"]), 2),
                    "final_score": float(r.get("final_score", 0.72)),
                    "ml_score": float(r.get("ml_score", 0.70)),
                    "strategy": strat_display,
                    "entry_snapshot": _parse_entry_snapshot(r.get("entry_snapshot")),
                    "segment": "NSE Equity Derivatives",
                    "n_legs": 1
                }
            )
            trades.append(tr_rec)
            equity_curve.append({
                "time": f"{date_str} {en_hm}",
                "balance": cur_bal,
                "pnl": net,
                "trade_id": tr_rec.id
            })
            daily_trades_count[date_str] = daily_trades_count.get(date_str, 0) + 1

        scorecard = ScorecardGenerator.generate(
            trades=trades,
            equity_curve=equity_curve,
            initial_capital=capital,
            parameters=base_params
        )

        scorecard["generated_csv"] = generated_csv_name
        scorecard["is_recomputed"] = recompute_signals
        if "summary" in scorecard and isinstance(scorecard["summary"], dict):
            scorecard["summary"]["generated_csv"] = generated_csv_name
            scorecard["summary"]["is_recomputed"] = recompute_signals

        try:
            from trading_engine.backtest_engine.feeder import BacktestFeeder
            feeder = BacktestFeeder()
            spot_start = max(date_from, (pd.to_datetime(date_to) - pd.Timedelta(days=8)).strftime("%Y-%m-%d"))
            spot_df = feeder.load_spot_candles("BANKNIFTY", spot_start, date_to)
            if not spot_df.empty:
                sample_df = spot_df if len(spot_df) <= 1875 else spot_df.iloc[-1875:]
                times = [t.strftime("%Y-%m-%d %H:%M") if hasattr(t, "strftime") else str(t)[:16] for t in sample_df["timestamp"]]
                opens = sample_df["open"].tolist()
                highs = sample_df["high"].tolist()
                lows = sample_df["low"].tolist()
                closes = sample_df["close"].tolist()
                vols = sample_df["volume"].tolist() if "volume" in sample_df else [0.0] * len(sample_df)
                scorecard["spotCandles"] = [
                    {"time": t, "open": float(o), "high": float(h), "low": float(l), "close": float(c), "volume": float(v)}
                    for t, o, h, l, c, v in zip(times, opens, highs, lows, closes, vols)
                ]
            else:
                scorecard["spotCandles"] = []
        except Exception:
            scorecard["spotCandles"] = []

        return scorecard

    @classmethod
    def _clean_ist_timestamp(cls, s: Any) -> datetime:
        """Parses timestamp string to tz-naive IST datetime, stripping UTC +00:00 suffixes."""
        if isinstance(s, datetime):
            if s.tzinfo is not None:
                s = s.replace(tzinfo=None)
            return s
        raw = str(s).strip()
        if "+" in raw:
            raw = raw.split("+")[0].strip()
        elif "Z" in raw:
            raw = raw.replace("Z", "").strip()
        try:
            return pd.to_datetime(raw).to_pydatetime()
        except Exception:
            return datetime.now()

    @classmethod
    def _get_symbol_candidates(
        cls,
        symbol: str,
        date_from: str,
        date_to: str,
        recompute_signals: bool = False,
        capital: float = 20000.0,
        max_trades_day: int = 4,
        blocked_intervals: Optional[List[Tuple[str, str]]] = None
    ) -> List[Dict[str, Any]]:
        sym = symbol.strip().upper()
        candidates: List[Dict[str, Any]] = []

        # 1. NIFTY
        if sym in ("NIFTY", "NIFTY50", "NIFTY 50"):
            lot_size = get_lot_size("NIFTY")
            segment = "NSE"
            cand_files = BENCHMARK_20K_CANDIDATES if capital <= 50000.0 else BENCHMARK_100K_CANDIDATES
            target_csv = cls._resolve_cached_csv("NIFTY", cand_files, date_from, date_to)

            if recompute_signals or not target_csv:
                df = cls._simulate_nifty_period(date_from, date_to, capital=capital, max_trades_day=max_trades_day, blocked_intervals=blocked_intervals)
                LOCAL_BENCHMARK_DIR.mkdir(parents=True, exist_ok=True)
                ts_s = datetime.now().strftime("%Y%m%d_%H%M%S")
                out_p = LOCAL_BENCHMARK_DIR / f"NIFTY_dynamic_{date_from.replace('-', '')}_{date_to.replace('-', '')}_{ts_s}_trades.csv"
                if df is not None and not df.empty:
                    df = cls._apply_option_tick_replay_df(df, "NIFTY")
                    df.to_csv(out_p, index=False)
                else:
                    pd.DataFrame(columns=["entry_time", "exit_time", "symbol", "direction", "strategy", "entry_price", "exit_price", "stop_loss", "target", "quantity", "n_legs", "option_premium", "transaction_costs", "pnl", "result", "exit_reason", "tick_replayed"]).to_csv(out_p, index=False)
            else:
                df = pd.read_csv(target_csv)
                if df is not None and not df.empty:
                    en_dates = df["entry_time"].astype(str).str.slice(0, 10)
                    if en_dates.max() < date_to and not ((en_dates >= date_from) & (en_dates <= date_to)).any():
                        df = cls._simulate_nifty_period(date_from, date_to, capital=capital, max_trades_day=max_trades_day, blocked_intervals=blocked_intervals)
                        if df is not None and not df.empty:
                            df = cls._apply_option_tick_replay_df(df, "NIFTY")

            if df is not None and not df.empty:
                for idx, r in df.iterrows():
                    dt_en = cls._clean_ist_timestamp(r["entry_time"])
                    dt_ex = cls._clean_ist_timestamp(r["exit_time"])
                    d_str = dt_en.strftime("%Y-%m-%d")
                    if d_str < date_from or d_str > date_to:
                        continue
                    en_hm = dt_en.strftime("%H:%M")
                    if blocked_intervals and any(st <= en_hm < et for st, et in blocked_intervals):
                        continue

                    prem = float(r["option_premium"])
                    ex_prem = float(r["exit_price"])
                    pts = ex_prem - prem
                    sl = float(r.get("stop_loss", prem - 15.0))
                    tgt = float(r.get("target", prem + 30.0))
                    res = str(r.get("result", "WIN" if pts > 0 else "LOSS"))
                    ex_rsn = str(r.get("exit_reason") or ("Target Hit" if res == "WIN" else "Stop Loss Hit"))
                    strat_raw = str(r.get("strategy", ""))
                    if "btc" in strat_raw.lower() or "continuation" in strat_raw.lower():
                        strat_display = "BTC-01 Bull-Trend (CALL)"
                    elif "trap" in strat_raw.lower() or "brr" in strat_raw.lower():
                        strat_display = "BRR-01 Bear-Trap (CALL)"
                    else:
                        strat_display = "Bearish Momentum (PUT)"

                    candidates.append({
                        "symbol": "NIFTY",
                        "segment": segment,
                        "lot_size": lot_size,
                        "dt_en": dt_en,
                        "dt_ex": dt_ex,
                        "date_str": d_str,
                        "day_str": dt_en.strftime("%A"),
                        "en_time_str": dt_en.strftime("%H:%M:%S"),
                        "ex_time_str": dt_ex.strftime("%H:%M:%S"),
                        "direction": str(r.get("direction", "CALL")),
                        "contract_symbol": str(r.get("symbol", "NIFTY OPT")),
                        "strike": _parse_strike(r.get("symbol", "")) or float(r.get("entry_price", 24000.0)),
                        "strategy": strat_display,
                        "entry_rate": prem,
                        "exit_rate": ex_prem,
                        "points": pts,
                        "stop_loss": sl,
                        "target": tgt,
                        "spot_entry": float(r.get("entry_price", 24000.0)),
                        "result": res,
                        "exit_reason": ex_rsn,
                        "ml_score": float(r.get("ml_score", 0.72)),
                        "flow_score": float(r.get("flow_score", 0.5)),
                        "tech_score": float(r.get("tech_score", 1.0)),
                        "final_score": float(r.get("final_score", 0.72)),
                        "entry_snapshot": _parse_entry_snapshot(r.get("entry_snapshot")),
                    })

        # 2. SENSEX
        elif sym in ("SENSEX", "BSESEN", "BSE_SENSEX"):
            lot_size = get_lot_size("SENSEX")
            segment = "BSE"
            target_csv = cls._resolve_cached_csv("SENSEX", BENCHMARK_SENSEX_CANDIDATES, date_from, date_to)

            if recompute_signals or not target_csv:
                df = cls._simulate_sensex_period(date_from, date_to, max_trades_day=max_trades_day, blocked_intervals=blocked_intervals)
                LOCAL_BENCHMARK_DIR.mkdir(parents=True, exist_ok=True)
                ts_s = datetime.now().strftime("%Y%m%d_%H%M%S")
                out_p = LOCAL_BENCHMARK_DIR / f"SENSEX_dynamic_{date_from.replace('-', '')}_{date_to.replace('-', '')}_{ts_s}_trades.csv"
                if df is not None and not df.empty:
                    df = cls._apply_option_tick_replay_df(df, "SENSEX")
                    df.to_csv(out_p, index=False)
                else:
                    pd.DataFrame(columns=["entry_time", "exit_time", "symbol", "direction", "strategy", "entry_price", "exit_price", "stop_loss", "target", "quantity", "n_legs", "option_premium", "transaction_costs", "pnl", "result", "exit_reason", "tick_replayed"]).to_csv(out_p, index=False)
            else:
                df = pd.read_csv(target_csv)
                if df is not None and not df.empty:
                    en_dates = df["entry_time"].astype(str).str.slice(0, 10)
                    if en_dates.max() < date_to and not ((en_dates >= date_from) & (en_dates <= date_to)).any():
                        df = cls._simulate_sensex_period(date_from, date_to, max_trades_day=max_trades_day, blocked_intervals=blocked_intervals)
                        if df is not None and not df.empty:
                            df = cls._apply_option_tick_replay_df(df, "SENSEX")

            if df is not None and not df.empty:
                for idx, r in df.iterrows():
                    dt_en = cls._clean_ist_timestamp(r["entry_time"])
                    dt_ex = cls._clean_ist_timestamp(r["exit_time"])
                    d_str = dt_en.strftime("%Y-%m-%d")
                    if d_str < date_from or d_str > date_to:
                        continue
                    en_hm = dt_en.strftime("%H:%M")
                    if blocked_intervals and any(st <= en_hm < et for st, et in blocked_intervals):
                        continue

                    prem = float(r["option_premium"])
                    ex_prem = float(r["exit_price"])
                    pts = ex_prem - prem
                    sl = float(r.get("stop_loss", prem - 22.0))
                    tgt = float(r.get("target", prem + 32.0))
                    res = str(r.get("result", "WIN" if pts > 0 else "LOSS"))
                    ex_rsn = str(r.get("exit_reason") or ("Target Hit" if res == "WIN" else "Stop Loss Hit"))
                    strat_raw = str(r.get("strategy", ""))
                    if "trap" in strat_raw.lower() or "brr" in strat_raw.lower() or "call" in strat_raw.lower():
                        strat_display = "BRR-01 Bear-Trap (CALL)"
                    else:
                        strat_display = "Bearish Momentum (PUT)"

                    candidates.append({
                        "symbol": "SENSEX",
                        "segment": segment,
                        "lot_size": lot_size,
                        "dt_en": dt_en,
                        "dt_ex": dt_ex,
                        "date_str": d_str,
                        "day_str": dt_en.strftime("%A"),
                        "en_time_str": dt_en.strftime("%H:%M:%S"),
                        "ex_time_str": dt_ex.strftime("%H:%M:%S"),
                        "direction": str(r.get("direction", "CALL")),
                        "contract_symbol": str(r.get("symbol", "SENSEX OPT")),
                        "strike": _parse_strike(r.get("symbol", "")) or float(r.get("entry_price", 78000.0)),
                        "strategy": strat_display,
                        "entry_rate": prem,
                        "exit_rate": ex_prem,
                        "points": pts,
                        "stop_loss": sl,
                        "target": tgt,
                        "spot_entry": float(r.get("entry_price", 78000.0)),
                        "result": res,
                        "exit_reason": ex_rsn,
                        "ml_score": float(r.get("ml_score", 0.70)),
                        "flow_score": float(r.get("flow_score", 0.5)),
                        "tech_score": float(r.get("tech_score", 1.0)),
                        "final_score": float(r.get("final_score", 0.70)),
                        "entry_snapshot": _parse_entry_snapshot(r.get("entry_snapshot")),
                    })

        # 3. BANKNIFTY
        elif sym in ("BANKNIFTY", "BANKNIFTY-I", "NIFTY BANK", "CNXBAN", "NIFTYBANK", "BANK"):
            lot_size = get_lot_size("BANKNIFTY")
            segment = "NSE"
            target_csv = None
            for p in BENCHMARK_BANKNIFTY_CANDIDATES:
                if p.exists() and p.stat().st_size > 1000:
                    target_csv = p
                    break
            if not target_csv:
                target_csv = next((p for p in BENCHMARK_BANKNIFTY_CANDIDATES if p.exists()), None)

            if recompute_signals or not target_csv:
                df = cls._simulate_banknifty_period(date_from, date_to, max_trades_day=max_trades_day, blocked_intervals=blocked_intervals)
            else:
                df = pd.read_csv(target_csv)

            if df is not None and not df.empty:
                for idx, r in df.iterrows():
                    dt_en = cls._clean_ist_timestamp(r["entry_time"])
                    dt_ex = cls._clean_ist_timestamp(r["exit_time"])
                    d_str = dt_en.strftime("%Y-%m-%d")
                    if d_str < date_from or d_str > date_to:
                        continue
                    en_hm = dt_en.strftime("%H:%M")
                    if blocked_intervals and any(st <= en_hm < et for st, et in blocked_intervals):
                        continue

                    prem = float(r["option_premium"])
                    ex_prem = float(r["exit_price"])
                    pts = ex_prem - prem
                    sl = float(r.get("stop_loss", prem - 25.0))
                    tgt = float(r.get("target", prem + 50.0))
                    res = str(r.get("result", "WIN" if pts > 0 else "LOSS"))
                    ex_rsn = str(r.get("exit_reason") or ("Target Hit" if res == "WIN" else "Stop Loss Hit"))
                    strat_display = str(r.get("strategy", "BANKNIFTY Balanced Pro"))

                    candidates.append({
                        "symbol": "BANKNIFTY",
                        "segment": segment,
                        "lot_size": lot_size,
                        "dt_en": dt_en,
                        "dt_ex": dt_ex,
                        "date_str": d_str,
                        "day_str": dt_en.strftime("%A"),
                        "en_time_str": dt_en.strftime("%H:%M:%S"),
                        "ex_time_str": dt_ex.strftime("%H:%M:%S"),
                        "direction": str(r.get("direction", "CALL")),
                        "contract_symbol": str(r.get("symbol", "BANKNIFTY OPT")),
                        "strike": _parse_strike(r.get("symbol", "")) or float(r.get("entry_price", 51000.0)),
                        "strategy": strat_display,
                        "entry_rate": prem,
                        "exit_rate": ex_prem,
                        "points": pts,
                        "stop_loss": sl,
                        "target": tgt,
                        "spot_entry": float(r.get("entry_price", 51000.0)),
                        "result": res,
                        "exit_reason": ex_rsn,
                        "ml_score": float(r.get("ml_score", 0.74)),
                        "flow_score": float(r.get("flow_score", 0.5)),
                        "tech_score": float(r.get("tech_score", 1.0)),
                        "final_score": float(r.get("final_score", 0.74))
                    })

        # 4. CRUDEOIL
        elif sym in ("CRUDEOIL", "CRUDEOILM", "MCX_CRUDEOIL"):
            lot_size = get_lot_size("CRUDEOIL")
            segment = "MCX"
            target_csv = None
            for p in BENCHMARK_CRUDE_CANDIDATES:
                if p.exists() and p.stat().st_size > 1000:
                    target_csv = p
                    break

            if recompute_signals or not target_csv:
                df = cls.load_crude_candles(date_from, date_to, warmup_days=4)
                if not df.empty and len(df) >= 35:
                    evaluator = UnifiedAITraderStrategy()
                    df = evaluator.prepare_crude_indicator_frame(df, predict_all_rows=True)
            else:
                df = pd.read_csv(target_csv)

            if df is not None and not df.empty and "option_premium" in df.columns:
                for idx, r in df.iterrows():
                    dt_en = cls._clean_ist_timestamp(r["entry_time"])
                    dt_ex = cls._clean_ist_timestamp(r["exit_time"])
                    d_str = dt_en.strftime("%Y-%m-%d")
                    if d_str < date_from or d_str > date_to:
                        continue
                    en_hm = dt_en.strftime("%H:%M")
                    if blocked_intervals and any(st <= en_hm < et for st, et in blocked_intervals):
                        continue

                    prem = float(r["option_premium"])
                    ex_prem = float(r["exit_price"])
                    pts = ex_prem - prem
                    sl = float(r.get("stop_loss", prem - 15.0))
                    tgt = float(r.get("target", prem + 28.0))
                    res = str(r.get("result", "WIN" if pts > 0 else "LOSS"))
                    ex_rsn = str(r.get("exit_reason") or ("Target Hit" if res == "WIN" else "Stop Loss Hit"))
                    strat_display = str(r.get("strategy", "MCX CRUDE 1H-Trend Dual XGBoost"))

                    candidates.append({
                        "symbol": "CRUDEOIL",
                        "segment": segment,
                        "lot_size": lot_size,
                        "dt_en": dt_en,
                        "dt_ex": dt_ex,
                        "date_str": d_str,
                        "day_str": dt_en.strftime("%A"),
                        "en_time_str": dt_en.strftime("%H:%M:%S"),
                        "ex_time_str": dt_ex.strftime("%H:%M:%S"),
                        "direction": str(r.get("direction", "CALL")),
                        "contract_symbol": str(r.get("symbol", "CRUDEOIL OPT")),
                        "strike": _parse_strike(r.get("symbol", "")) or float(r.get("entry_price", 8800.0)),
                        "strategy": strat_display,
                        "entry_rate": prem,
                        "exit_rate": ex_prem,
                        "points": pts,
                        "stop_loss": sl,
                        "target": tgt,
                        "spot_entry": float(r.get("entry_price", 8800.0)),
                        "result": res,
                        "exit_reason": ex_rsn,
                        "ml_score": float(r.get("ml_score", 0.50)),
                        "flow_score": float(r.get("flow_score", 0.5)),
                        "tech_score": float(r.get("tech_score", 1.0)),
                        "final_score": float(r.get("final_score", 0.50))
                    })

        # 5. GOLD
        elif sym in ("GOLD", "GOLDM", "MCX_GOLD"):
            lot_size = get_lot_size("GOLD")
            segment = "MCX"
            target_csv = None
            for p in BENCHMARK_GOLD_CANDIDATES:
                if p.exists() and p.stat().st_size > 1000:
                    target_csv = p
                    break

            if not recompute_signals and target_csv:
                df = pd.read_csv(target_csv)
            else:
                df = None

            if df is not None and not df.empty and "option_premium" in df.columns:
                for idx, r in df.iterrows():
                    dt_en = cls._clean_ist_timestamp(r["entry_time"])
                    dt_ex = cls._clean_ist_timestamp(r["exit_time"])
                    d_str = dt_en.strftime("%Y-%m-%d")
                    if d_str < date_from or d_str > date_to:
                        continue
                    en_hm = dt_en.strftime("%H:%M")
                    if blocked_intervals and any(st <= en_hm < et for st, et in blocked_intervals):
                        continue

                    prem = float(r["option_premium"])
                    ex_prem = float(r["exit_price"])
                    pts = ex_prem - prem
                    sl = float(r.get("stop_loss", prem - 20.0))
                    tgt = float(r.get("target", prem + 45.0))
                    res = str(r.get("result", "WIN" if pts > 0 else "LOSS"))
                    ex_rsn = str(r.get("exit_reason") or ("Target Hit" if res == "WIN" else "Stop Loss Hit"))
                    strat_display = str(r.get("strategy", "MCX GOLD 1H-Trend Bullion XGBoost"))

                    candidates.append({
                        "symbol": "GOLD",
                        "segment": segment,
                        "lot_size": lot_size,
                        "dt_en": dt_en,
                        "dt_ex": dt_ex,
                        "date_str": d_str,
                        "day_str": dt_en.strftime("%A"),
                        "en_time_str": dt_en.strftime("%H:%M:%S"),
                        "ex_time_str": dt_ex.strftime("%H:%M:%S"),
                        "direction": str(r.get("direction", "CALL")),
                        "contract_symbol": str(r.get("symbol", "GOLD FUT")),
                        "strike": float(r.get("entry_price", 148000.0)),
                        "strategy": strat_display,
                        "entry_rate": prem,
                        "exit_rate": ex_prem,
                        "points": pts,
                        "stop_loss": sl,
                        "target": tgt,
                        "spot_entry": float(r.get("entry_price", 148000.0)),
                        "result": res,
                        "exit_reason": ex_rsn,
                        "ml_score": float(r.get("ml_score", 0.65)),
                        "flow_score": float(r.get("flow_score", 0.5)),
                        "tech_score": float(r.get("tech_score", 1.0)),
                        "final_score": float(r.get("final_score", 0.65))
                    })

        return candidates

    @classmethod
    def _run_multi_symbol_backtest(cls, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Executes parallel multi-symbol / multi-segment institutional backtest.
        Features:
        1. Common Capital: Single shared capital pool across all selected symbols/segments.
        2. Parallel Execution: Allows concurrent positions across different symbols/segments.
        3. Single Symbol Lock: Restricts trading within the same symbol (max 1 active position at a time per symbol).
        4. Auto-Strategy: Automatically binds each symbol to its institutional AI model.
        """
        date_from = str(params.get("dateFrom") or params.get("startDate") or "2026-05-04").strip()[:10]
        date_to = str(params.get("dateTo") or params.get("endDate") or "2026-11-03").strip()[:10]
        capital = float(params.get("capital") or 20000.0)
        sizing_mode = str(params.get("sizingMode") or params.get("sizing_mode") or "compounding_7pct").strip()

        from trading_engine.core.sync_switches import load_sync_switches
        _def_max_t = int(load_sync_switches().get("r04_unified_max_trades_per_day", 0))
        raw_max_trades = params.get("maxTradesPerDay", params.get("max_trades_per_day", _def_max_t))
        try:
            max_trades_day = int(raw_max_trades) if raw_max_trades is not None and str(raw_max_trades).lower() not in ("0", "all", "none", "uncapped") else 0
        except Exception:
            max_trades_day = 4

        seg_rules = {
            "index": cls._load_risk_and_segment_rules(params, segment_key="index"),
            "mcx": cls._load_risk_and_segment_rules(params, segment_key="mcx"),
            "gold": cls._load_risk_and_segment_rules(params, segment_key="gold"),
        }

        def _seg_key_for(sym_name: str) -> str:
            return get_segment_key(sym_name)

        from trading_engine.core.trading_rules import resolve_recompute_signals
        recompute_signals = resolve_recompute_signals(params)

        # 1. Resolve selected symbols and segments
        raw_symbols = params.get("symbols")
        if isinstance(raw_symbols, str):
            req_symbols = [s.strip().upper() for s in raw_symbols.split(",") if s.strip()]
        elif isinstance(raw_symbols, list):
            req_symbols = [str(s).strip().upper() for s in raw_symbols if str(s).strip()]
        else:
            req_symbols = []

        if not req_symbols:
            raw_sym = str(params.get("symbol") or "ALL").strip().upper()
            if "," in raw_sym:
                req_symbols = [s.strip().upper() for s in raw_sym.split(",") if s.strip()]
            else:
                req_symbols = [raw_sym]

        raw_segments = params.get("segments") or params.get("segment") or ["ALL"]
        if isinstance(raw_segments, str):
            segments = [s.strip().upper() for s in raw_segments.split(",") if s.strip()]
        else:
            segments = [str(s).strip().upper() for s in raw_segments if str(s).strip()]

        is_all_segments = ("ALL" in segments) or (not segments)
        target_symbols: List[str] = []

        if ("ALL" in req_symbols) or (not req_symbols):
            if is_all_segments or "NSE" in segments:
                target_symbols.append("NIFTY")
            if is_all_segments or "BSE" in segments:
                target_symbols.append("SENSEX")
            if is_all_segments or "MCX" in segments:
                target_symbols.extend(["CRUDEOIL", "GOLD"])
        else:
            for s in req_symbols:
                s_up = s.upper()
                if s_up not in target_symbols:
                    target_symbols.append(s_up)

        # 2. Gather candidates across all target symbols
        all_candidates: List[Dict[str, Any]] = []
        for s in target_symbols:
            s_rules = seg_rules[_seg_key_for(s)]
            cands = cls._get_symbol_candidates(
                symbol=s,
                date_from=date_from,
                date_to=date_to,
                recompute_signals=recompute_signals,
                capital=capital,
                max_trades_day=max_trades_day,
                blocked_intervals=s_rules["blocked_intervals"]
            )
            all_candidates.extend(cands)

        # Sort chronologically by entry timestamp
        all_candidates.sort(key=lambda c: (c["dt_en"], c["symbol"]))

        base_params = {
            "symbol": "ALL" if ("ALL" in req_symbols or len(target_symbols) > 1) else target_symbols[0],
            "symbols": target_symbols,
            "segments": segments,
            "strategy": "⚡ Auto-Select Strategy (Institutional AI Models)",
            "dateFrom": date_from,
            "dateTo": date_to,
            "capital": capital,
            "sizingMode": sizing_mode,
            "maxTradesPerDay": max_trades_day,
            "tradingWindow": "Dynamic Parallel Portfolio (Shared Margin | 1 Position / Symbol Lock)",
            "recomputeSignals": recompute_signals,
        }

        if not all_candidates:
            res = ScorecardGenerator.generate([], [], capital, base_params)
            res["spotCandles"] = []
            return res

        # 3. Chronological Parallel Timeline Simulation
        cur_bal = capital
        free_margin = capital
        active_trades: Dict[str, Dict[str, Any]] = {}
        completed_trades: List[TradeRecord] = []
        daily_trades_count: Dict[Tuple[str, str], int] = {}
        seg_loss_state: Dict[Tuple[str, str], Tuple[int, Optional[datetime], bool]] = {}

        equity_curve: List[Dict[str, Any]] = [{
            "time": f"{date_from} 09:15",
            "balance": round(cur_bal, 2),
            "pnl": 0.0,
            "trade_id": "INIT"
        }]

        for cand in all_candidates:
            t_en = cand["dt_en"]
            sym = cand["symbol"]
            d_str = cand["date_str"]
            s_key = _seg_key_for(sym)
            s_rules = seg_rules[s_key]

            # Step A: Close any active trades that have reached or passed their exit timestamp
            expiring_syms = [s for s, act in active_trades.items() if act["dt_ex"] <= t_en]
            expiring_syms.sort(key=lambda s: active_trades[s]["dt_ex"])
            for s in expiring_syms:
                act = active_trades.pop(s)
                net = act["net"]
                margin = act["margin"]
                cur_bal = round(cur_bal + net, 2)
                free_margin = round(free_margin + margin + net, 2)
                completed_trades.append(act["record"])
                equity_curve.append({
                    "time": act["dt_ex"].strftime("%Y-%m-%d %H:%M"),
                    "balance": round(cur_bal, 2),
                    "pnl": round(net, 2),
                    "trade_id": act["record"].id
                })
                act_s_key = _seg_key_for(s)
                act_rules = seg_rules[act_s_key]
                act_d_str = act["record"].date
                prev_c, _, _ = seg_loss_state.get((act_d_str, act_s_key), (0, None, False))
                seg_loss_state[(act_d_str, act_s_key)] = cls._advance_loss_safeguard(
                    net, act["dt_ex"], prev_c,
                    act_rules["max_consec"], act_rules["cooldown_mins"], act_rules["pause_mins"],
                )

            # Step B: RESTRICTION WITHIN SAME SYMBOL (or segment when R-01 disabled)
            from trading_engine.core.sync_switches import is_switch_enabled
            if is_switch_enabled("r01_shared_portfolio_margin", True):
                if sym in active_trades:
                    continue
            else:
                if any(_seg_key_for(s) == s_key for s in active_trades):
                    continue

            # Segment-level blocked intervals, loss-streak cooldown, 2-loss block & daily stop
            en_hm = t_en.strftime("%H:%M")
            if any(start_t <= en_hm < end_t for start_t, end_t in s_rules["blocked_intervals"]):
                continue
            _, blk_until, d_stopped = seg_loss_state.get((d_str, s_key), (0, None, False))
            if d_stopped:
                continue
            if blk_until is not None and t_en < blk_until:
                continue

            # Step C: Max trades per day per symbol
            if max_trades_day > 0 and daily_trades_count.get((d_str, sym), 0) >= max_trades_day:
                continue

            # Step D: Affordability Check + SmartStrike Fallback from Common Free Capital
            prem = cand["entry_rate"]
            ex_prem = cand["exit_rate"]
            pts_val = cand["points"]
            lot_size = cand["lot_size"]
            cost_1_lot = prem * lot_size
            if free_margin <= 0:
                continue
            if cost_1_lot > free_margin:
                opt_res = SmartStrikeOptimizer.optimize_strike_selection(
                    underlying=sym,
                    spot_price=float(cand.get("spot_entry") or 24000.0),
                    direction=str(cand.get("direction", "CALL")),
                    current_dt=t_en,
                    available_capital=free_margin,
                    total_capital=cur_bal,
                    sizing_mode=sizing_mode,
                    allow_basket=False,
                )
                if not opt_res.get("success") or not opt_res.get("selected") or opt_res.get("is_basket"):
                    continue
                opt_w = opt_res["selected"]
                prem = float(opt_w["premium"])
                cost_1_lot = prem * lot_size
                if cost_1_lot > free_margin:
                    continue
                is_win_opt = (cand.get("result") == "WIN") or (pts_val > 0)
                if is_win_opt:
                    ex_prem = float(opt_w["target_price"])
                    pts_val = float(opt_w["target_pts"])
                else:
                    ex_prem = float(opt_w["sl_price"])
                    pts_val = -float(opt_w["sl_pts"])
                cand["contract_symbol"] = str(opt_w["contract_symbol"])
                cand["strike"] = float(opt_w["strike"])
                cand["target"] = float(opt_w["target_price"])
                cand["stop_loss"] = float(opt_w["sl_price"])
                cand["points"] = pts_val

            max_affordable_lots = int(free_margin // cost_1_lot)
            if max_affordable_lots < 1:
                continue

            # Step E: Position Sizing
            if sizing_mode == "fixed_1":
                lots = 1
            elif sizing_mode == "conservative":
                usable = cur_bal * 0.85
                affordable_bracket = int(usable // cost_1_lot) if cost_1_lot > 0 else 1
                if cur_bal < 50000:
                    desired = 1
                elif cur_bal < 100000:
                    desired = 2 if sym == "NIFTY" else 3
                elif cur_bal < 200000:
                    desired = 4 if sym == "NIFTY" else 6
                elif cur_bal < 500000:
                    desired = 7 if sym == "NIFTY" else 12
                else:
                    desired = 10 if sym == "NIFTY" else 20
                lots = max(1, min(desired, max_affordable_lots))
            elif sizing_mode == "compounding_4pct":
                risk_pt = max(1.0, abs(prem - cand["stop_loss"]))
                risk_per_lot = risk_pt * lot_size
                desired = int((cur_bal * 0.04) // risk_per_lot)
                lots = max(1, min(max_affordable_lots, min(100, max(1, desired))))
            else:
                # Default: compounding_7pct
                risk_pt = max(1.0, abs(prem - cand["stop_loss"]))
                risk_per_lot = risk_pt * lot_size
                max_lots_cap = get_max_lots(sym)
                desired = UnifiedAITraderStrategy.calculate_lots(cur_bal, s_rules["risk_frac"], risk_per_lot, max_lots=max_lots_cap)
                lots = max(1, min(max_affordable_lots, desired))

            lots = min(lots, max_affordable_lots)
            if lots <= 0:
                continue

            qty = lots * lot_size
            margin_allocated = round(prem * qty, 2)
            free_margin = round(free_margin - margin_allocated, 2)
            daily_trades_count[(d_str, sym)] = daily_trades_count.get((d_str, sym), 0) + 1

            # Step F: Calculate PnL & statutory charges
            pts = round(ex_prem - prem, 2)
            gross = round(pts * qty, 2)
            if sym in ("CRUDEOIL", "GOLD"):
                commission = UnifiedAITraderStrategy.calculate_charges(lots, qty, is_commodity=True)
            else:
                chg_obj = CostCalculator.calculate_charges(
                    entry_price=prem, exit_price=ex_prem, units=qty, is_option=True,
                    symbol=sym, lots=lots, lot_size=lot_size,
                )
                commission = round(chg_obj.total, 2)

            net = round(gross - commission, 2)
            roi = (net / margin_allocated * 100.0) if margin_allocated > 0 else 0.0
            trade_idx = len(completed_trades) + len(active_trades) + 1
            fscore = cand["final_score"]

            record = TradeRecord(
                id=f"TR_{trade_idx:04d}",
                date=cand["date_str"],
                day=cand["day_str"],
                symbol=sym,
                contract_symbol=cand["contract_symbol"],
                side="BULLISH" if cand["direction"] == "CALL" else "BEARISH",
                action="BUY_CE" if cand["direction"] == "CALL" else "BUY_PE",
                option_type="CE" if cand["direction"] == "CALL" else "PE",
                strike=cand["strike"],
                indicator=cand["strategy"],
                probability=f"{int(fscore * 100)}%",
                entry_time=cand["en_time_str"],
                entry_rate=round(prem, 2),
                exit_time=cand["ex_time_str"],
                exit_rate=round(ex_prem, 2),
                exit_reason=cand["exit_reason"],
                points=round(pts, 2),
                gross_pnl=round(gross, 2),
                charges=round(commission, 2),
                net_pnl=round(net, 2),
                roi_pct=round(roi, 2),
                lots=lots,
                units=qty,
                metadata={
                    "spot_entry": cand["spot_entry"],
                    "spot_tgt": cand.get("spot_tgt", cand["target"]),
                    "spot_sl": cand.get("spot_sl", cand["stop_loss"]),
                    "target_px": round(float(cand["target"]), 2),
                    "sl_px": round(float(cand["stop_loss"]), 2),
                    "ml_score": cand["ml_score"],
                    "flow_score": cand["flow_score"],
                    "tech_score": cand["tech_score"],
                    "final_score": cand["final_score"],
                    "segment": cand["segment"],
                    "entry_snapshot": _parse_entry_snapshot(cand.get("entry_snapshot")),
                }
            )

            active_trades[sym] = {
                "sym": sym,
                "dt_en": t_en,
                "dt_ex": cand["dt_ex"],
                "lots": lots,
                "qty": qty,
                "margin": margin_allocated,
                "net": net,
                "record": record
            }

        # Step G: Close any remaining active trades at simulation end
        remaining_syms = sorted(active_trades.keys(), key=lambda s: active_trades[s]["dt_ex"])
        for s in remaining_syms:
            act = active_trades.pop(s)
            net = act["net"]
            margin = act["margin"]
            cur_bal = round(cur_bal + net, 2)
            free_margin = round(free_margin + margin + net, 2)
            completed_trades.append(act["record"])
            equity_curve.append({
                "time": act["dt_ex"].strftime("%Y-%m-%d %H:%M"),
                "balance": round(cur_bal, 2),
                "pnl": round(net, 2),
                "trade_id": act["record"].id
            })

        # Step H: Sort completed trades chronologically by date and entry timestamp
        completed_trades.sort(key=lambda t: (t.date, t.entry_time))
        for i, tr in enumerate(completed_trades):
            tr.id = f"TR_{i+1:04d}"

        # 4. Generate scorecard & execution log
        scorecard = ScorecardGenerator.generate(
            trades=completed_trades,
            equity_curve=equity_curve,
            initial_capital=capital,
            parameters=base_params
        )

        # Attach sample spot candles for first symbol
        try:
            from trading_engine.backtest_engine.feeder import BacktestFeeder
            feeder = BacktestFeeder()
            primary_sym = target_symbols[0] if target_symbols else "NIFTY"
            spot_start = max(date_from, (pd.to_datetime(date_to) - pd.Timedelta(days=8)).strftime("%Y-%m-%d"))
            spot_df = feeder.load_spot_candles(primary_sym, spot_start, date_to)
            if not spot_df.empty:
                sample_df = spot_df if len(spot_df) <= 1875 else spot_df.iloc[-1875:]
                times = [t.strftime("%Y-%m-%d %H:%M") if hasattr(t, "strftime") else str(t)[:16] for t in sample_df["timestamp"]]
                opens = sample_df["open"].tolist()
                highs = sample_df["high"].tolist()
                lows = sample_df["low"].tolist()
                closes = sample_df["close"].tolist()
                vols = sample_df["volume"].tolist() if "volume" in sample_df else [0.0] * len(sample_df)
                scorecard["spotCandles"] = [
                    {"time": t, "open": float(o), "high": float(h), "low": float(l), "close": float(c), "volume": float(v)}
                    for t, o, h, l, c, v in zip(times, opens, highs, lows, closes, vols)
                ]
            else:
                scorecard["spotCandles"] = []
        except Exception:
            scorecard["spotCandles"] = []

        return scorecard
