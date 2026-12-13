"""CLI Trading Engine: runs XGBoost or CatBoost, generates entry/exit signals, and prints Point Report."""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import joblib
import numpy as np
import pandas as pd

from self_engine.data_loader import (
    flush_option_lookup_cache,
    get_connection,
    load_option_day_bars,
    load_spot_candles,
    lookup_atm_option_contract,
)
from self_engine.features import FEATURE_COLUMNS, build_features
from self_engine.setups import detect_setups

DEFAULT_ARTIFACTS_DIR = Path(__file__).resolve().parent / "artifacts"


@dataclass
class Trade:
    entry_time: pd.Timestamp
    exit_time: pd.Timestamp
    direction: str  # CALL or PUT
    contract: str
    entry_price: float
    exit_price: float
    points: float
    qty: int
    gross_pnl: float
    charges: float
    net_pnl: float
    exit_reason: str
    prob: float
    missing_bars: int = 0
    incomplete_data: bool = False
    features: Dict[str, float] = field(default_factory=dict)


def _lot_size(symbol: str) -> int:
    s = symbol.upper().strip()
    if s in ("SENSEX", "BSESEN"):
        return 20
    if s in ("BANKNIFTY", "CNXBAN"):
        return 30
    return 65


def calc_charges(symbol: str, entry_price: float, exit_price: float, qty: int) -> float:
    """Flat Rs.20/order NSE/BSE options charges."""
    buy_v = float(entry_price) * qty
    sell_v = float(exit_price) * qty
    brok = 40.0
    stt = sell_v * 0.0015
    exch_rate = 0.0003250 if symbol.upper().strip() in ("SENSEX", "BSESEN") else 0.0003553
    exch = (buy_v + sell_v) * exch_rate
    sebi = (buy_v + sell_v) * 0.000001
    stamp = buy_v * 0.00003
    gst = 0.18 * (brok + exch + sebi)
    return brok + stt + exch + sebi + stamp + gst


def load_model(model_type: str, symbol: str, model_path: Optional[str], artifacts_dir: Path):
    sym_u = symbol.upper().strip()
    if model_path:
        path = Path(model_path)
    else:
        ext = "joblib" if model_type == "xgboost" else "cbm"
        path = artifacts_dir / f"{model_type}_{sym_u}.{ext}"

    if not path.exists():
        raise FileNotFoundError(
            f"Model file not found: {path}. Train it first with:\n"
            f"  ./venv/bin/python -m self_engine.train --model {model_type} --symbol {sym_u} --till YYYY-MM-DD --candles 20000"
        )

    if model_type == "xgboost":
        m = joblib.load(path)
    else:
        from catboost import CatBoostClassifier

        m = CatBoostClassifier()
        m.load_model(str(path))

    # Resolve exact feature list expected by this model version
    model_features = None
    meta_path = path.with_name(f"{path.stem}_meta.json")
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text())
            if isinstance(meta.get("features"), list) and meta["features"]:
                model_features = list(meta["features"])
        except Exception:
            pass
    if model_features is None:
        if hasattr(m, "feature_names_in_"):
            model_features = list(m.feature_names_in_)
        elif hasattr(m, "feature_names_") and m.feature_names_:
            model_features = list(m.feature_names_)
        else:
            model_features = list(FEATURE_COLUMNS)

    return m, path, model_features


def run_backtest(
    model_type: str,
    symbol: str,
    start_date: str,
    end_date: str,
    mode: str = "option",
    target_pts: float = 25.0,
    sl_pts: float = 15.0,
    prob_threshold: float = 0.45,
    prob_margin: float = 0.05,
    cooldown_bars: int = 5,
    exit_on_reversal: bool = True,
    lots: int = 1,
    adx_min: Optional[float] = None,
    adx_max: Optional[float] = None,
    rsi_min: Optional[float] = None,
    rsi_max: Optional[float] = None,
    time_from: str = "09:20",
    time_to: str = "15:00",
    strict_option: bool = True,
    slippage_pts: float = 0.0,
    initial_capital: Optional[float] = None,
    max_lots: int = 25,
    est_option_charges: bool = False,
    est_option_prem: float = 150.0,
    est_delta: float = 0.50,
    model_path: Optional[str] = None,
    artifacts_dir: Path = DEFAULT_ARTIFACTS_DIR,
) -> Dict:
    model, resolved_path, model_features = load_model(model_type, symbol, model_path, artifacts_dir)
    raw_df = load_spot_candles(symbol, start_date, end_date)
    if raw_df.empty:
        raise RuntimeError(f"No 1-minute candles found for {symbol} between {start_date} and {end_date}")

    feat_df = build_features(raw_df)
    is_meta = "is_call_setup" in model_features
    if is_meta:
        setups_df = detect_setups(raw_df)
        p_call = np.zeros(len(feat_df), dtype=float)
        p_put = np.zeros(len(feat_df), dtype=float)
        if not setups_df.empty:
            p_win = model.predict_proba(setups_df[model_features].astype(float))[:, 1]
            b_idx = setups_df["bar_idx"].to_numpy(dtype=int)
            s_dir = setups_df["setup_dir"].to_numpy(dtype=int)
            call_m = s_dir == 1
            put_m = s_dir == 2
            p_call[b_idx[call_m]] = p_win[call_m]
            p_put[b_idx[put_m]] = p_win[put_m]
    else:
        probs = model.predict_proba(feat_df[model_features])
        # probs columns: [P(FLAT=0), P(CALL=1), P(PUT=2)]
        p_call = probs[:, 1]
        p_put = probs[:, 2]

    trades: List[Trade] = []
    unit_lot = _lot_size(symbol)
    qty = max(1, int(lots)) * unit_lot
    use_compounding = initial_capital is not None and float(initial_capital) > 0.0
    use_est_opt = bool(est_option_charges or (use_compounding and mode == "spot"))
    equity = float(initial_capital) if use_compounding else 0.0
    min_lots_used = None
    max_lots_used = 0
    skipped_insufficient_capital = 0
    conn_holder = [None]

    def _settle_trade(pos: Dict, exit_px: float, ts: pd.Timestamp, exit_reason: str) -> None:
        nonlocal equity, min_lots_used, max_lots_used
        t_qty = int(pos["qty"])
        t_lots = t_qty // unit_lot
        if pos["is_option"]:
            pts = _calc_points(pos, exit_px) - slippage_pts
            gpnl = pts * t_qty
            chg = calc_charges(symbol, pos["entry_px"], exit_px, t_qty)
        elif use_est_opt:
            spot_pts = _calc_points(pos, exit_px)
            pts = spot_pts * est_delta - slippage_pts
            gpnl = pts * t_qty
            est_exit = max(0.05, est_option_prem + spot_pts * est_delta)
            chg = calc_charges(symbol, est_option_prem, est_exit, t_qty)
        else:
            pts = _calc_points(pos, exit_px) - slippage_pts
            gpnl = pts * t_qty
            chg = 0.0
        npnl = gpnl - chg
        if use_compounding:
            equity += npnl
        min_lots_used = t_lots if min_lots_used is None else min(min_lots_used, t_lots)
        max_lots_used = max(max_lots_used, t_lots)
        trades.append(
            Trade(
                entry_time=pos["entry_time"],
                exit_time=ts,
                direction=pos["direction"],
                contract=pos["contract"],
                entry_price=round(pos["entry_px"], 2),
                exit_price=round(exit_px, 2),
                points=round(pts, 2),
                qty=t_qty,
                gross_pnl=round(gpnl, 2),
                charges=round(chg, 2),
                net_pnl=round(npnl, 2),
                exit_reason=exit_reason,
                prob=round(pos["prob"], 4),
                missing_bars=pos["missing_bars"],
                incomplete_data=pos["incomplete_data"],
                features=pos["features"],
            )
        )

    def lazy_conn():
        if conn_holder[0] is None:
            conn_holder[0] = get_connection()
        return conn_holder[0]

    option_cache: Dict[tuple, pd.DataFrame] = {}
    unresolved_positions: List[Dict] = []
    skipped_missing_option = 0
    missing_option_bars = 0

    open_pos: Optional[Dict] = None
    last_exit_idx = -999

    timestamps = feat_df["timestamp"].tolist()
    opens = feat_df["open"].to_numpy(dtype=float)
    highs = feat_df["high"].to_numpy(dtype=float)
    lows = feat_df["low"].to_numpy(dtype=float)
    closes = feat_df["close"].to_numpy(dtype=float)

    try:
        for i in range(len(feat_df)):
            ts = timestamps[i]
            hm = ts.strftime("%H:%M")
            day_str = ts.strftime("%Y-%m-%d")

            # 1. Manage open position
            if open_pos is not None:
                has_bar = (not open_pos["is_option"]) or (ts in open_pos["opt_bars"])

                # Force close if day rolled over or EOD 15:15 reached
                if day_str != open_pos["date"] or hm >= "15:15":
                    if open_pos["is_option"] and (day_str != open_pos["date"] or not has_bar):
                        # Never invent an executable exit price without a real bar at EOD
                        missing_option_bars += 1
                        unresolved_positions.append({
                            "entry_time": str(open_pos["entry_time"]),
                            "eod_time": str(ts),
                            "direction": open_pos["direction"],
                            "contract": open_pos["contract"],
                            "entry_price": round(open_pos["entry_px"], 2),
                            "missing_bars": open_pos["missing_bars"] + 1,
                            "reason": "Missing option bar at EOD/rollover",
                        })
                        open_pos = None
                        last_exit_idx = i
                        continue

                    exit_px = _get_bar_price(open_pos, ts, closes[i], "close")
                    _settle_trade(open_pos, exit_px, ts, "EOD Square-Off (15:15)")
                    open_pos = None
                    last_exit_idx = i
                    continue

                # Never evaluate SL/Target/Reversal on a stale price when option bar is missing
                if not has_bar:
                    missing_option_bars += 1
                    open_pos["missing_bars"] += 1
                    open_pos["incomplete_data"] = True
                    continue

                bar_hi = _get_bar_price(open_pos, ts, highs[i] if open_pos["direction"] == "CALL" else lows[i], "high")
                bar_lo = _get_bar_price(open_pos, ts, lows[i] if open_pos["direction"] == "CALL" else highs[i], "low")
                bar_cl = _get_bar_price(open_pos, ts, closes[i], "close")
                open_pos["last_px"] = bar_cl

                exit_px = None
                exit_reason = None

                if open_pos["is_option"]:
                    if bar_lo <= open_pos["entry_px"] - sl_pts:
                        exit_px = open_pos["entry_px"] - sl_pts
                        exit_reason = f"Stop Loss (-{sl_pts:.1f} pts)"
                    elif bar_hi >= open_pos["entry_px"] + target_pts:
                        exit_px = open_pos["entry_px"] + target_pts
                        exit_reason = f"Target Hit (+{target_pts:.1f} pts)"
                else:
                    if open_pos["direction"] == "CALL":
                        if lows[i] <= open_pos["entry_px"] - sl_pts:
                            exit_px = open_pos["entry_px"] - sl_pts
                            exit_reason = f"Stop Loss (-{sl_pts:.1f} pts)"
                        elif highs[i] >= open_pos["entry_px"] + target_pts:
                            exit_px = open_pos["entry_px"] + target_pts
                            exit_reason = f"Target Hit (+{target_pts:.1f} pts)"
                    else:
                        if highs[i] >= open_pos["entry_px"] + sl_pts:
                            exit_px = open_pos["entry_px"] + sl_pts
                            exit_reason = f"Stop Loss (-{sl_pts:.1f} pts)"
                        elif lows[i] <= open_pos["entry_px"] - target_pts:
                            exit_px = open_pos["entry_px"] - target_pts
                            exit_reason = f"Target Hit (+{target_pts:.1f} pts)"

                # Signal reversal exit
                if exit_reason is None and exit_on_reversal:
                    opp_prob = p_put[i] if open_pos["direction"] == "CALL" else p_call[i]
                    cur_prob = p_call[i] if open_pos["direction"] == "CALL" else p_put[i]
                    if opp_prob >= prob_threshold and opp_prob > cur_prob + prob_margin:
                        exit_px = bar_cl
                        exit_reason = "Signal Reversal"

                if exit_reason is not None and exit_px is not None:
                    _settle_trade(open_pos, exit_px, ts, exit_reason)
                    open_pos = None
                    last_exit_idx = i
                continue

            # 2. Check for new entry signal (within configured time window)
            if not (time_from <= hm <= time_to):
                continue
            if (i - last_exit_idx) < cooldown_bars:
                continue

            row_adx = float(feat_df["adx_14"].iloc[i])
            row_rsi = float(feat_df["rsi_14"].iloc[i])
            if adx_min is not None and row_adx < adx_min:
                continue
            if adx_max is not None and row_adx > adx_max:
                continue
            if rsi_min is not None and row_rsi < rsi_min:
                continue
            if rsi_max is not None and row_rsi > rsi_max:
                continue

            pc, pp = float(p_call[i]), float(p_put[i])
            direction = None
            sig_prob = 0.0
            if pc >= prob_threshold and pc > pp + prob_margin:
                direction, sig_prob = "CALL", pc
            elif pp >= prob_threshold and pp > pc + prob_margin:
                direction, sig_prob = "PUT", pp

            if direction is None:
                continue

            entry_feats = {col: round(float(feat_df[col].iloc[i]), 4) for col in FEATURE_COLUMNS}
            entry_feats["p_call"] = round(pc, 4)
            entry_feats["p_put"] = round(pp, 4)
            entry_feats["spot"] = round(float(closes[i]), 2)

            # Resolve entry price (real option contract if mode == 'option' and DB has data)
            is_opt = False
            contract_name = f"{symbol.upper()} SPOT {direction}"
            entry_px = closes[i]
            opt_bars_map: Dict[pd.Timestamp, tuple] = {}

            if mode == "option":
                found = lookup_atm_option_contract(lazy_conn, symbol, ts, closes[i], direction)
                if found is not None:
                    contract_name, _strike, opt_ltp = found
                    cache_key = (contract_name, day_str)
                    if cache_key not in option_cache:
                        option_cache[cache_key] = load_option_day_bars(lazy_conn, contract_name, day_str)
                    odf = option_cache[cache_key]
                    if not odf.empty:
                        tmp_map: Dict[pd.Timestamp, tuple] = {}
                        for row in odf.itertuples(index=False):
                            tmp_map[row.timestamp] = (float(row.open), float(row.high), float(row.low), float(row.close))
                        # Use the actual option bar close at signal timestamp (never stale option_chain.ltp)
                        if ts in tmp_map:
                            is_opt = True
                            opt_bars_map = tmp_map
                            entry_px = tmp_map[ts][3]
                if not is_opt and strict_option:
                    skipped_missing_option += 1
                    continue

            if use_compounding:
                cost_per_lot = (float(entry_px) if is_opt else float(est_option_prem)) * unit_lot
                if cost_per_lot <= 0 or equity < cost_per_lot:
                    skipped_insufficient_capital += 1
                    continue
                trade_lots = min(max(1, int(max_lots)), int(equity // cost_per_lot))
                trade_qty = trade_lots * unit_lot
            else:
                trade_qty = qty

            open_pos = {
                "entry_time": ts,
                "date": day_str,
                "direction": direction,
                "contract": contract_name,
                "entry_px": float(entry_px),
                "last_px": float(entry_px),
                "entry_spot": float(closes[i]),
                "is_option": is_opt,
                "opt_bars": opt_bars_map,
                "prob": sig_prob,
                "qty": trade_qty,
                "missing_bars": 0,
                "incomplete_data": False,
                "features": entry_feats,
            }

        if open_pos is not None:
            unresolved_positions.append({
                "entry_time": str(open_pos["entry_time"]),
                "eod_time": str(timestamps[-1]),
                "direction": open_pos["direction"],
                "contract": open_pos["contract"],
                "entry_price": round(open_pos["entry_px"], 2),
                "missing_bars": open_pos["missing_bars"],
                "reason": "Dataset ended with open position",
            })
            open_pos = None
    finally:
        flush_option_lookup_cache()
        if conn_holder[0] is not None:
            conn_holder[0].close()

    n_trades = len(trades)
    wins = [t for t in trades if t.points > 0]
    losses = [t for t in trades if t.points <= 0]
    win_rate = (len(wins) / n_trades * 100.0) if n_trades > 0 else 0.0
    total_gain = sum(t.points for t in wins)
    total_loss = abs(sum(t.points for t in losses))
    net_point = sum(t.points for t in trades)
    total_gross_pnl = sum(t.gross_pnl for t in trades)
    total_charges = sum(t.charges for t in trades)
    total_net_pnl = sum(t.net_pnl for t in trades)
    incomplete_trades = sum(1 for t in trades if t.incomplete_data)

    eq = float(initial_capital) if use_compounding else 0.0
    peak = eq
    max_dd = 0.0
    max_dd_pct = 0.0
    for t in trades:
        eq += t.net_pnl
        if eq > peak:
            peak = eq
        dd = peak - eq
        if dd > max_dd:
            max_dd = dd
        if peak > 0 and (dd / peak * 100.0) > max_dd_pct:
            max_dd_pct = dd / peak * 100.0

    roi_pct = ((eq - float(initial_capital)) / float(initial_capital) * 100.0) if use_compounding else 0.0

    return {
        "model_type": model_type,
        "model_path": str(resolved_path),
        "symbol": symbol.upper(),
        "start": start_date,
        "end": end_date,
        "mode": mode,
        "lots": lots,
        "qty": qty,
        "use_compounding": use_compounding,
        "initial_capital": round(float(initial_capital), 2) if use_compounding else None,
        "ending_capital": round(eq, 2) if use_compounding else None,
        "roi_pct": round(roi_pct, 2) if use_compounding else None,
        "min_lots_used": min_lots_used,
        "max_lots_used": max_lots_used if use_compounding else None,
        "skipped_insufficient_capital": skipped_insufficient_capital,
        "use_est_option_charges": use_est_opt and mode == "spot",
        "est_option_prem": est_option_prem,
        "est_delta": est_delta,
        "num_trades": n_trades,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(win_rate, 2),
        "total_point_gain": round(total_gain, 2),
        "total_point_loose": round(total_loss, 2),
        "net_point": round(net_point, 2),
        "total_gross_pnl": round(total_gross_pnl, 2),
        "total_charges": round(total_charges, 2),
        "total_net_pnl": round(total_net_pnl, 2),
        "slippage_pts": slippage_pts,
        "max_drawdown": round(max_dd, 2),
        "max_drawdown_pct": round(max_dd_pct, 2),
        "skipped_missing_option": skipped_missing_option,
        "missing_option_bars": missing_option_bars,
        "incomplete_trades": incomplete_trades,
        "unresolved_positions": unresolved_positions,
        "trades": trades,
        "candles": raw_df,
    }


def _get_bar_price(pos: Dict, ts: pd.Timestamp, spot_px: float, field: str) -> float:
    if pos["is_option"]:
        bar = pos["opt_bars"].get(ts)
        if bar is not None:
            idx = {"open": 0, "high": 1, "low": 2, "close": 3}[field]
            return bar[idx]
        return pos["last_px"]
    return float(spot_px)


def _calc_points(pos: Dict, exit_px: float) -> float:
    if pos["is_option"] or pos["direction"] == "CALL":
        return float(exit_px) - pos["entry_px"]
    return pos["entry_px"] - float(exit_px)


def print_report(result: Dict, show_trades: bool = False) -> None:
    if show_trades and result["trades"]:
        print("\n--- Trade-by-Trade Signals ---")
        print(f"{'#':>3}  {'Entry Time':19}  {'Exit Time':19}  {'Dir':4}  {'Contract':24}  {'Entry':>8}  {'Exit':>8}  {'Pts':>8}  {'Charges':>8}  {'Net PnL':>10}  {'Prob':>6}  {'Exit Reason'}")
        for idx, t in enumerate(result["trades"], 1):
            print(
                f"{idx:>3}  {str(t.entry_time):19}  {str(t.exit_time):19}  {t.direction:4}  "
                f"{t.contract[:24]:24}  {t.entry_price:8.2f}  {t.exit_price:8.2f}  "
                f"{t.points:+8.2f}  {t.charges:8.2f}  {t.net_pnl:+10.2f}  {t.prob:6.3f}  {t.exit_reason}"
            )

    print("\n" + "=" * 54)
    print(f"  TRADING ENGINE REPORT ({result['model_type'].upper()} | {result['symbol']} | {result['mode'].upper()})")
    print(f"  Period: {result['start']} to {result['end']} | Lots: {result['lots']} ({result['qty']} qty)")
    print("=" * 54)
    print(f"  Number of Trades  : {result['num_trades']} ({result['wins']}W / {result['losses']}L)")
    print(f"  Win Rate          : {result['win_rate']:.2f}%")
    print(f"  Total Point Gain  : +{result['total_point_gain']:.2f}")
    print(f"  Total Point Loose : -{result['total_point_loose']:.2f}")
    print(f"  Net Point         : {result['net_point']:+.2f}")
    slip_note = f" (after {result.get('slippage_pts', 0.0):.2f}pt slip, pre-charges)" if result.get("slippage_pts", 0.0) > 0 else " (pre-charges)"
    print(f"  Gross PnL         : {result['total_gross_pnl']:+.2f}{slip_note}")
    chg_note = f" (est. {result['est_delta']:.2f}d opt @ Rs.{result['est_option_prem']:.0f})" if result.get("use_est_option_charges") else ""
    print(f"  Total Charges     : -{result['total_charges']:.2f}{chg_note}")
    print(f"  Net PnL           : {result['total_net_pnl']:+.2f}")
    if result.get("use_compounding"):
        print(
            f"  Capital           : {result['initial_capital']:,.2f} -> {result['ending_capital']:,.2f} "
            f"({result['roi_pct']:+.2f}% ROI) | Lots: {result['min_lots_used']}-{result['max_lots_used']} "
            f"| Skipped(LowCap)={result['skipped_insufficient_capital']}"
        )
        print(f"  Realized Max DD   : {result.get('max_drawdown', 0.0):.2f} ({result.get('max_drawdown_pct', 0.0):.2f}% of peak equity)")
    else:
        print(f"  Realized Max DD   : {result.get('max_drawdown', 0.0):.2f} (closed-trade equity)")
    if result["mode"] == "option":
        print(
            f"  Data Integrity    : Skipped(NoOpt)={result.get('skipped_missing_option', 0)} | "
            f"Unresolved={len(result.get('unresolved_positions', []))} | "
            f"IncompleteTrades={result.get('incomplete_trades', 0)} | "
            f"MissingBars={result.get('missing_option_bars', 0)}"
        )
    print("=" * 54)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run CLI Trading Engine with XGBoost or CatBoost")
    parser.add_argument("--model", choices=["xgboost", "catboost"], required=True, help="Model to use")
    parser.add_argument("--model-path", default=None, help="Optional explicit path to trained model")
    parser.add_argument("--symbol", default="NIFTY", help="Spot symbol (default: NIFTY)")
    parser.add_argument("--start", required=True, help="Backtest start date YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="Backtest end date YYYY-MM-DD")
    parser.add_argument("--mode", choices=["option", "spot"], default="option", help="Point calculation mode (default: option)")
    parser.add_argument("--target", type=float, default=25.0, help="Target points (default: 25.0)")
    parser.add_argument("--sl", type=float, default=15.0, help="Stop-loss points (default: 15.0)")
    parser.add_argument("--prob", type=float, default=0.45, help="Entry probability threshold (default: 0.45)")
    parser.add_argument("--margin", type=float, default=0.05, help="Min prob lead over opposite direction (default: 0.05)")
    parser.add_argument("--cooldown", type=int, default=5, help="Cooldown bars after exit (default: 5)")
    parser.add_argument("--lots", type=int, default=1, help="Number of lots for PnL/charges (default: 1)")
    parser.add_argument("--slippage", type=float, default=0.0, help="Slippage points per round-trip trade (default: 0.0)")
    parser.add_argument("--capital", type=float, default=None, help="Initial capital for compounding lot sizing (e.g. 25000)")
    parser.add_argument("--max-lots", type=int, default=25, help="Max lots cap when compounding (default: 25)")
    parser.add_argument("--est-option-charges", action="store_true", help="In spot mode, estimate NSE option charges & delta-scaled PnL")
    parser.add_argument("--est-option-prem", type=float, default=150.0, help="Assumed ATM option premium for spot-mode charges/lot sizing (default: 150)")
    parser.add_argument("--est-delta", type=float, default=0.50, help="Assumed ATM option delta in spot-mode est. charges (default: 0.50)")
    parser.add_argument("--no-reversal-exit", action="store_true", help="Disable exit on opposite signal")
    parser.add_argument("--allow-spot-fallback", action="store_true", help="Allow spot fallback when option data missing")
    parser.add_argument("--show-trades", action="store_true", help="Print every trade")
    parser.add_argument("--csv", default=None, help="Optional path to export trades CSV")
    args = parser.parse_args()

    res = run_backtest(
        model_type=args.model,
        symbol=args.symbol,
        start_date=args.start,
        end_date=args.end,
        mode=args.mode,
        target_pts=args.target,
        sl_pts=args.sl,
        prob_threshold=args.prob,
        prob_margin=args.margin,
        cooldown_bars=args.cooldown,
        exit_on_reversal=not args.no_reversal_exit,
        lots=args.lots,
        strict_option=not args.allow_spot_fallback,
        slippage_pts=args.slippage,
        initial_capital=args.capital,
        max_lots=args.max_lots,
        est_option_charges=args.est_option_charges,
        est_option_prem=args.est_option_prem,
        est_delta=args.est_delta,
        model_path=args.model_path,
    )
    print_report(res, show_trades=args.show_trades)

    if args.csv:
        df_out = pd.DataFrame([t.__dict__ for t in res["trades"]])
        df_out.to_csv(args.csv, index=False)
        print(f"Exported {len(df_out)} trades -> {args.csv}")


if __name__ == "__main__":
    main()
