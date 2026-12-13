"""Lookback Window & Probability Optimizer (80K..140K narrowed to 1-candle gap)."""

from __future__ import annotations

import argparse
import csv
import json
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from self_engine.data_loader import (
    get_connection,
    load_option_day_bars,
    load_spot_candles,
    load_spot_candles_till,
    lookup_atm_option_contract,
)
from self_engine.engine import _calc_points, _get_bar_price, _lot_size, calc_charges
from self_engine.features import FEATURE_COLUMNS, build_features, create_labels
from self_engine.train import (
    DEFAULT_ARTIFACTS_DIR,
    _save_model_and_meta,
    train_catboost,
    train_xgboost,
)

PROB_GRID = [0.36, 0.38, 0.40, 0.42, 0.44, 0.45, 0.46, 0.48, 0.50, 0.52, 0.54, 0.56, 0.58, 0.60, 0.62, 0.65]


def _preload_nov25_option_cache(symbol: str, test_df: pd.DataFrame, trade_date: str = "2026-11-25") -> Dict[Tuple[int, str], Tuple[str, float, Dict]]:
    """Pre-fetch real ATM option contracts and day bars for every bar on test_df so prob sweeps are instant."""
    cache: Dict[Tuple[int, str], Tuple[str, float, Dict]] = {}
    day_bars_cache: Dict[str, Dict[pd.Timestamp, Tuple[float, float, float, float]]] = {}

    timestamps = test_df["timestamp"].tolist()
    closes = test_df["close"].to_numpy(dtype=float)

    with get_connection() as conn:
        for i, ts in enumerate(timestamps):
            hm = ts.strftime("%H:%M")
            if not ("09:20" <= hm <= "15:00"):
                continue
            for direction in ("CALL", "PUT"):
                found = lookup_atm_option_contract(conn, symbol, ts, closes[i], direction)
                if found is None:
                    continue
                contract_name, _strike, opt_ltp = found
                if contract_name not in day_bars_cache:
                    odf = load_option_day_bars(conn, contract_name, trade_date)
                    bmap: Dict[pd.Timestamp, Tuple[float, float, float, float]] = {}
                    for r in odf.itertuples(index=False):
                        bmap[r.timestamp] = (float(r.open), float(r.high), float(r.low), float(r.close))
                    day_bars_cache[contract_name] = bmap
                bmap = day_bars_cache[contract_name]
                if bmap:
                    cache[(i, direction)] = (contract_name, float(opt_ltp), bmap)
    return cache


def _simulate_fast(
    symbol: str,
    test_df: pd.DataFrame,
    p_call: np.ndarray,
    p_put: np.ndarray,
    opt_cache: Dict[Tuple[int, str], Tuple[str, float, Dict]],
    prob_threshold: float,
    target_pts: float = 40.0,
    sl_pts: float = 15.0,
    margin: float = 0.05,
    cooldown_bars: int = 5,
    lots: int = 1,
) -> Dict:
    qty = max(1, int(lots)) * _lot_size(symbol)
    timestamps = test_df["timestamp"].tolist()
    highs = test_df["high"].to_numpy(dtype=float)
    lows = test_df["low"].to_numpy(dtype=float)
    closes = test_df["close"].to_numpy(dtype=float)

    open_pos: Optional[Dict] = None
    last_exit_idx = -999
    trades = []

    for i in range(len(test_df)):
        ts = timestamps[i]
        hm = ts.strftime("%H:%M")
        day_str = ts.strftime("%Y-%m-%d")

        if open_pos is not None:
            if day_str != open_pos["date"] or hm >= "15:15":
                exit_px = open_pos["last_px"] if day_str != open_pos["date"] else _get_bar_price(open_pos, ts, closes[i], "close")
                pts = _calc_points(open_pos, exit_px)
                gpnl = pts * qty
                chg = calc_charges(symbol, open_pos["entry_px"], exit_px, qty) if open_pos["is_option"] else 0.0
                trades.append((pts, gpnl, chg, gpnl - chg))
                open_pos = None
                last_exit_idx = i
                continue

            bar_hi = _get_bar_price(open_pos, ts, highs[i] if open_pos["direction"] == "CALL" else lows[i], "high")
            bar_lo = _get_bar_price(open_pos, ts, lows[i] if open_pos["direction"] == "CALL" else highs[i], "low")
            bar_cl = _get_bar_price(open_pos, ts, closes[i], "close")
            open_pos["last_px"] = bar_cl

            exit_px = None
            if open_pos["is_option"]:
                if bar_lo <= open_pos["entry_px"] - sl_pts:
                    exit_px = open_pos["entry_px"] - sl_pts
                elif bar_hi >= open_pos["entry_px"] + target_pts:
                    exit_px = open_pos["entry_px"] + target_pts
            else:
                if open_pos["direction"] == "CALL":
                    if lows[i] <= open_pos["entry_px"] - sl_pts:
                        exit_px = open_pos["entry_px"] - sl_pts
                    elif highs[i] >= open_pos["entry_px"] + target_pts:
                        exit_px = open_pos["entry_px"] + target_pts
                else:
                    if highs[i] >= open_pos["entry_px"] + sl_pts:
                        exit_px = open_pos["entry_px"] + sl_pts
                    elif lows[i] <= open_pos["entry_px"] - target_pts:
                        exit_px = open_pos["entry_px"] - target_pts

            if exit_px is not None:
                pts = _calc_points(open_pos, exit_px)
                gpnl = pts * qty
                chg = calc_charges(symbol, open_pos["entry_px"], exit_px, qty) if open_pos["is_option"] else 0.0
                trades.append((pts, gpnl, chg, gpnl - chg))
                open_pos = None
                last_exit_idx = i
            continue

        if not ("09:20" <= hm <= "15:00"):
            continue
        if (i - last_exit_idx) < cooldown_bars:
            continue

        pc, pp = float(p_call[i]), float(p_put[i])
        direction = None
        if pc >= prob_threshold and pc > pp + margin:
            direction = "CALL"
        elif pp >= prob_threshold and pp > pc + margin:
            direction = "PUT"
        if direction is None:
            continue

        cached = opt_cache.get((i, direction))
        if cached is not None:
            contract_name, entry_px, opt_bars = cached
            is_opt = True
        else:
            contract_name, entry_px, opt_bars = f"{symbol} SPOT {direction}", float(closes[i]), {}
            is_opt = False

        open_pos = {
            "date": day_str,
            "direction": direction,
            "contract": contract_name,
            "entry_px": entry_px,
            "last_px": entry_px,
            "is_option": is_opt,
            "opt_bars": opt_bars,
        }

    n_trades = len(trades)
    wins = sum(1 for t in trades if t[0] > 0)
    win_rate = (wins / n_trades * 100.0) if n_trades > 0 else 0.0
    net_pts = sum(t[0] for t in trades)
    gross_pnl = sum(t[1] for t in trades)
    charges = sum(t[2] for t in trades)
    net_pnl = sum(t[3] for t in trades)
    return {
        "prob": prob_threshold,
        "num_trades": n_trades,
        "wins": wins,
        "losses": n_trades - wins,
        "win_rate": round(win_rate, 2),
        "net_point": round(net_pts, 2),
        "gross_pnl": round(gross_pnl, 2),
        "charges": round(charges, 2),
        "net_pnl": round(net_pnl, 2),
    }


def _rank_key(row: Dict, min_trades: int = 4, min_wr: float = 60.0) -> Tuple:
    """Strict preference: (trades >= min_trades & WR >= 60%) -> highest net_pnl."""
    nt = row["num_trades"]
    wr = row["win_rate"]
    pnl = row["net_pnl"]
    if nt >= min_trades and wr >= min_wr:
        return (3, pnl, wr, nt)
    if nt >= min_trades:
        return (2, wr, pnl, nt)
    if nt >= 1:
        return (1, nt, pnl, wr)
    return (0, -999999.0, 0.0, 0)


def optimize_model(
    model_type: str,
    symbol: str,
    X_all: pd.DataFrame,
    y_all: pd.Series,
    ts_all: pd.Series,
    nov25_df: pd.DataFrame,
    opt_cache: Dict,
    log_writer,
    min_n: int = 80000,
    max_n: int = 140000,
    min_trades: int = 4,
) -> Dict:
    X_test = nov25_df[FEATURE_COLUMNS]
    eval_cache: Dict[int, Dict] = {}

    def eval_n(n_candles: int, phase: str) -> Dict:
        if n_candles in eval_cache:
            return eval_cache[n_candles]
        t0 = time.time()
        X = X_all.iloc[-n_candles:]
        y = y_all.iloc[-n_candles:]
        split_idx = int(len(X) * 0.8)
        X_tr, y_tr = X.iloc[:split_idx], y.iloc[:split_idx]
        X_va, y_va = X.iloc[split_idx:], y.iloc[split_idx:]

        if model_type == "xgboost":
            model = train_xgboost(X_tr, y_tr, X_va, y_va)
        else:
            model = train_catboost(X_tr, y_tr, X_va, y_va)

        probs = model.predict_proba(X_test)
        p_call, p_put = probs[:, 1], probs[:, 2]

        prob_rows = []
        for p in PROB_GRID:
            r = _simulate_fast(symbol, nov25_df, p_call, p_put, opt_cache, prob_threshold=p, target_pts=40.0, sl_pts=15.0)
            r["n_candles"] = n_candles
            r["phase"] = phase
            prob_rows.append(r)
            log_writer.writerow([
                model_type, phase, n_candles, r["prob"], r["num_trades"],
                r["wins"], r["losses"], r["win_rate"], r["net_point"],
                r["gross_pnl"], r["charges"], r["net_pnl"],
            ])

        best_row = max(prob_rows, key=lambda r: _rank_key(r, min_trades=min_trades))
        best_row["score"] = _rank_key(best_row, min_trades=min_trades)
        best_row["model"] = model
        best_row["actual_start"] = str(ts_all.iloc[-n_candles])
        best_row["actual_end"] = str(ts_all.iloc[-1])
        elapsed = time.time() - t0
        print(
            f"[{model_type.upper():8s} | {phase:10s}] N={n_candles:6d} | "
            f"Best prob={best_row['prob']:.2f} | {best_row['num_trades']:2d}T "
            f"({best_row['wins']}W/{best_row['losses']}L, {best_row['win_rate']:5.1f}%) | "
            f"NetPts={best_row['net_point']:+6.2f} | NetPnL=₹{best_row['net_pnl']:+8.2f} ({elapsed:.1f}s)",
            flush=True,
        )
        eval_cache[n_candles] = best_row
        return best_row

    # Phase 1: Coarse scan across [80K, 140K] in 10K steps
    coarse_pts = list(range(min_n, max_n + 1, 10000))
    if coarse_pts[-1] != max_n:
        coarse_pts.append(max_n)
    coarse_res = [eval_n(n, "coarse") for n in coarse_pts]
    best_idx = max(range(len(coarse_res)), key=lambda idx: coarse_res[idx]["score"])
    low = coarse_pts[max(0, best_idx - 1)]
    high = coarse_pts[min(len(coarse_pts) - 1, best_idx + 1)]
    print(f"[{model_type.upper()}] Coarse winner N={coarse_pts[best_idx]} -> narrowing bracket [{low}, {high}]", flush=True)

    # Phase 2: Narrow bracket until 1-candle gap (high - low <= 1)
    step = 0
    while (high - low) > 1:
        step += 1
        span = high - low
        if span <= 4:
            for cand in range(low, high + 1):
                eval_n(cand, f"fine_{step}")
            cands = [(cand, eval_cache[cand]["score"]) for cand in range(low, high + 1)]
            best_c = max(cands, key=lambda x: x[1])[0]
            low = max(low, best_c - 1 if best_c == high else best_c)
            high = min(high, low + 1)
            break

        m1 = low + span // 3
        m2 = high - span // 3
        if m1 <= low:
            m1 = low + 1
        if m2 >= high:
            m2 = high - 1
        if m1 >= m2:
            m1 = (low + high) // 2
            m2 = m1 + 1

        r_low = eval_n(low, f"narrow_{step}")
        r_m1 = eval_n(m1, f"narrow_{step}")
        r_m2 = eval_n(m2, f"narrow_{step}")
        r_high = eval_n(high, f"narrow_{step}")

        best_pt = max([r_low, r_m1, r_m2, r_high], key=lambda r: r["score"])["n_candles"]
        if best_pt == low:
            high = m1
        elif best_pt == m1:
            high = m2
        elif best_pt == m2:
            low = m1
        else:
            low = m2

    eval_n(low, "final_1gap")
    eval_n(high, "final_1gap")
    print(f"[{model_type.upper()}] Closed to 1-candle gap: [{low}, {high}] (gap={high - low})", flush=True)

    overall_best = max(eval_cache.values(), key=lambda r: r["score"])
    return overall_best


def main() -> None:
    parser = argparse.ArgumentParser(description="Optimize lookback candles (80K..140K to 1-candle gap) and probability")
    parser.add_argument("--symbol", default="NIFTY")
    parser.add_argument("--till", default="2026-05-31")
    parser.add_argument("--min-candles", type=int, default=80000)
    parser.add_argument("--max-candles", type=int, default=140000)
    parser.add_argument("--min-trades", type=int, default=4)
    parser.add_argument("--models", choices=["xgboost", "catboost", "both"], default="both")
    args = parser.parse_args()

    print(f"Preloading {args.symbol} 1-min candles till {args.till} (up to {args.max_candles:,}+warmup)...", flush=True)
    raw_train = load_spot_candles_till(args.symbol, args.till, args.max_candles + 1000)
    feat_train = build_features(raw_train)
    labels = create_labels(feat_train, horizon=10, min_move=15.0)
    valid = labels >= 0
    feat_train = feat_train.loc[valid].reset_index(drop=True)
    X_all = feat_train[FEATURE_COLUMNS].copy()
    y_all = labels.loc[valid].reset_index(drop=True)
    ts_all = feat_train["timestamp"].reset_index(drop=True)
    print(f"Loaded {len(X_all):,} valid labeled bars ({ts_all.iloc[0]} -> {ts_all.iloc[-1]})", flush=True)

    if len(X_all) < args.max_candles:
        raise RuntimeError(f"Only {len(X_all)} bars available, need {args.max_candles}")

    print("Preloading 2026-11-25 spot + real option chain/bars...", flush=True)
    nov25_raw = load_spot_candles(args.symbol, "2026-11-25", "2026-11-25")
    nov25_feat = build_features(nov25_raw)
    opt_cache = _preload_nov25_option_cache(args.symbol, nov25_feat, "2026-11-25")
    print(f"Nov 25 ready: {len(nov25_feat)} spot bars, {len(opt_cache)} cached ATM option entries", flush=True)

    DEFAULT_ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    log_path = DEFAULT_ARTIFACTS_DIR / "optimization_log.csv"
    models_list = ["xgboost", "catboost"] if args.models == "both" else [args.models]

    winners = {}
    with open(log_path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "model", "phase", "n_candles", "prob", "num_trades", "wins", "losses",
            "win_rate", "net_point", "gross_pnl", "charges", "net_pnl",
        ])
        for mtype in models_list:
            print(f"\n==================== OPTIMIZING {mtype.upper()} ====================", flush=True)
            best = optimize_model(
                model_type=mtype,
                symbol=args.symbol,
                X_all=X_all,
                y_all=y_all,
                ts_all=ts_all,
                nov25_df=nov25_feat,
                opt_cache=opt_cache,
                log_writer=writer,
                min_n=args.min_candles,
                max_n=args.max_candles,
                min_trades=args.min_trades,
            )
            f.flush()
            winners[mtype] = best

            meta = {
                "model_type": mtype,
                "symbol": args.symbol.upper(),
                "till_date": args.till,
                "optimal_candles": int(best["n_candles"]),
                "optimal_prob": float(best["prob"]),
                "nov25_trades": int(best["num_trades"]),
                "nov25_win_rate": float(best["win_rate"]),
                "nov25_net_point": float(best["net_point"]),
                "nov25_net_pnl": float(best["net_pnl"]),
                "actual_start": best["actual_start"],
                "actual_end": best["actual_end"],
                "target_pts": 40.0,
                "sl_pts": 15.0,
                "reversal_exit": False,
                "features": FEATURE_COLUMNS,
            }
            saved = _save_model_and_meta(mtype, best["model"], args.symbol, DEFAULT_ARTIFACTS_DIR, meta)
            print(f"Saved optimal {mtype.upper()} model -> {saved}", flush=True)

    print("\n==================== FINAL OPTIMAL SUMMARY ====================", flush=True)
    for mtype, b in winners.items():
        print(
            f"{mtype.upper():8s} | N={b['n_candles']} | Prob={b['prob']:.2f} | "
            f"{b['num_trades']}T ({b['wins']}W/{b['losses']}L, {b['win_rate']:.2f}% WR) | "
            f"NetPts={b['net_point']:+.2f} | Gross=₹{b['gross_pnl']:+.2f} | "
            f"Charges=₹{b['charges']:.2f} | NetPnL=₹{b['net_pnl']:+.2f}",
            flush=True,
        )
    print(f"Full iteration log saved -> {log_path}", flush=True)


if __name__ == "__main__":
    main()
