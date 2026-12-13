"""Setup + Meta-Labeling Trainer & Pure-Model 6-Month OOS Evaluator.

Usage:
  ./venv/bin/python -m self_engine.meta_train --symbol NIFTY --till 2026-05-31 --target 25 --sl 20 --horizon 35
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Dict, List, Tuple

import joblib
import numpy as np
import pandas as pd
from sklearn.metrics import accuracy_score, roc_auc_score

from self_engine.data_loader import load_spot_candles, load_spot_candles_till
from self_engine.setups import SETUP_FEATURE_COLUMNS, detect_setups, label_setups

ARTIFACTS_DIR = Path(__file__).resolve().parent / "artifacts"
ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)


def _purged_three_way_split(
    df: pd.DataFrame,
    end_ts: pd.Series,
    train_frac: float = 0.70,
    val_frac: float = 0.15,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, int, int]:
    n = len(df)
    i_val = int(n * train_frac)
    i_test = int(n * (train_frac + val_frac))

    ts = df["timestamp"].to_numpy()
    val_start = ts[i_val]
    test_start = ts[i_test]
    end_arr = end_ts.to_numpy()

    train_idx = np.where((np.arange(n) < i_val) & (end_arr < val_start))[0]
    val_idx = np.where((np.arange(n) >= i_val) & (np.arange(n) < i_test) & (end_arr < test_start))[0]
    test_idx = np.arange(i_test, n)

    purged_train = i_val - len(train_idx)
    purged_val = (i_test - i_val) - len(val_idx)
    return train_idx, val_idx, test_idx, purged_train, purged_val


def _simulate_oos_spot(
    full_df: pd.DataFrame,
    setups_df: pd.DataFrame,
    probs: np.ndarray,
    prob_thr: float,
    target_pts: float,
    sl_pts: float,
    cooldown: int = 5,
    eod_hhmm: str = "15:15",
    lot_size: int = 65,
    eval_start: str = "2026-06-01",
    eval_end: str = "2026-11-30",
) -> Dict:
    """
    Strictly causal, non-overlapping fixed Target/SL spot simulation.
    NO trailing SL, NO chop filters, conservative SL-first on intrabar ties.
    """
    close = full_df["close"].to_numpy(dtype=float)
    high = full_df["high"].to_numpy(dtype=float)
    low = full_df["low"].to_numpy(dtype=float)
    ts_s = full_df["timestamp"]
    dates = ts_s.dt.date.to_numpy()
    hm = ts_s.dt.strftime("%H:%M").to_numpy()
    n = len(full_df)

    eval_mask = (ts_s.dt.strftime("%Y-%m-%d") >= eval_start) & (ts_s.dt.strftime("%Y-%m-%d") <= eval_end)
    trading_days = int(ts_s[eval_mask].dt.date.nunique())

    # Filter setups strictly to eval window and threshold
    setup_dates = setups_df["timestamp"].dt.strftime("%Y-%m-%d").to_numpy()
    cand_mask = (setup_dates >= eval_start) & (setup_dates <= eval_end) & (probs >= prob_thr)
    cands = setups_df.loc[cand_mask, ["bar_idx", "setup_dir", "setup_name", "timestamp"]].copy()
    cands["prob"] = probs[cand_mask]

    if cands.empty:
        return {
            "trades": 0, "wins": 0, "losses": 0, "wr": 0.0,
            "tpd": 0.0, "days": trading_days, "net_pts": 0.0,
            "gross_pnl": 0.0, "max_dd": 0.0, "pf": 0.0,
        }

    next_free_idx = 0
    pnls: List[float] = []
    wins = 0
    losses = 0
    win_pts = 0.0
    loss_pts = 0.0
    equity = 0.0
    peak = 0.0
    max_dd = 0.0

    for row in cands.itertuples(index=False):
        i = int(row.bar_idx)
        if i < next_free_idx or i >= n - 1:
            continue
        if dates[i + 1] != dates[i]:
            continue
        d = int(row.setup_dir)
        entry = close[i]
        exit_price = entry
        exit_idx = i + 1

        for j in range(i + 1, n):
            if dates[j] != dates[i]:
                exit_price = close[j - 1]
                exit_idx = j - 1
                break
            hi = high[j]
            lo = low[j]
            if d == 1:
                if lo <= entry - sl_pts:
                    exit_price = entry - sl_pts
                    exit_idx = j
                    break
                if hi >= entry + target_pts:
                    exit_price = entry + target_pts
                    exit_idx = j
                    break
            else:
                if hi >= entry + sl_pts:
                    exit_price = entry + sl_pts
                    exit_idx = j
                    break
                if lo <= entry - target_pts:
                    exit_price = entry - target_pts
                    exit_idx = j
                    break
            if hm[j] >= eod_hhmm:
                exit_price = close[j]
                exit_idx = j
                break
            exit_price = close[j]
            exit_idx = j

        pts = (exit_price - entry) if d == 1 else (entry - exit_price)
        pnls.append(pts)
        if pts > 0:
            wins += 1
            win_pts += pts
        else:
            losses += 1
            loss_pts += abs(pts)

        equity += pts * lot_size
        if equity > peak:
            peak = equity
        dd = peak - equity
        if dd > max_dd:
            max_dd = dd

        next_free_idx = exit_idx + cooldown

    trades = len(pnls)
    net_pts = float(sum(pnls))
    wr = (wins / trades * 100.0) if trades else 0.0
    tpd = trades / max(1, trading_days)
    pf = (win_pts / loss_pts) if loss_pts > 0 else (99.0 if win_pts > 0 else 0.0)
    return {
        "trades": trades,
        "wins": wins,
        "losses": losses,
        "wr": round(wr, 2),
        "tpd": round(tpd, 2),
        "days": trading_days,
        "net_pts": round(net_pts, 2),
        "gross_pnl": round(net_pts * lot_size, 2),
        "max_dd": round(max_dd, 2),
        "pf": round(pf, 2),
    }


def _train_xgb(X_tr, y_tr, X_va, y_va):
    from xgboost import XGBClassifier

    model = XGBClassifier(
        n_estimators=500,
        max_depth=4,
        learning_rate=0.03,
        subsample=0.8,
        colsample_bytree=0.75,
        min_child_weight=25,
        reg_alpha=1.0,
        reg_lambda=5.0,
        objective="binary:logistic",
        eval_metric="logloss",
        early_stopping_rounds=40,
        random_state=42,
        n_jobs=-1,
    )
    model.fit(X_tr, y_tr, eval_set=[(X_va, y_va)], verbose=False)
    return model, int(getattr(model, "best_iteration", -1)), float(getattr(model, "best_score", float("nan")))


def _train_catboost(X_tr, y_tr, X_va, y_va):
    from catboost import CatBoostClassifier

    model = CatBoostClassifier(
        iterations=800,
        depth=5,
        learning_rate=0.03,
        l2_leaf_reg=8.0,
        loss_function="Logloss",
        eval_metric="Logloss",
        random_seed=42,
        verbose=False,
        allow_writing_files=False,
    )
    model.fit(X_tr, y_tr, eval_set=(X_va, y_va), early_stopping_rounds=50, use_best_model=True)
    return model, int(model.get_best_iteration()), float(model.get_best_score()["validation"]["Logloss"])


def _print_val_summary(name: str, y_va: np.ndarray, p_va: np.ndarray, best_it: int, best_sc: float) -> Dict:
    auc = roc_auc_score(y_va, p_va) if len(np.unique(y_va)) > 1 else 0.5
    acc = accuracy_score(y_va, (p_va >= 0.5).astype(int))
    base_wr = float(y_va.mean() * 100.0)
    print(f"\n[{name}] Val best_iter={best_it} | best_logloss={best_sc:.4f} | AUC={auc:.4f} | Acc={acc*100:.2f}% | Base WR={base_wr:.2f}%")
    buckets = [(0.0, 0.40), (0.40, 0.45), (0.45, 0.50), (0.50, 0.55), (0.55, 0.60), (0.60, 1.01)]
    print("  Val calibration:")
    for lo, hi in buckets:
        m = (p_va >= lo) & (p_va < hi)
        if m.sum() == 0:
            continue
        print(f"    P[{lo:.2f},{min(hi,1.0):.2f}): n={int(m.sum()):5d} | avg_P={p_va[m].mean():.3f} | actual_WR={y_va[m].mean()*100:.2f}%")
    return {"auc": round(float(auc), 4), "acc": round(float(acc), 4), "base_wr": round(base_wr, 2), "best_iteration": best_it, "best_score": round(best_sc, 5)}


def _print_oos_sweep(name: str, oos_raw: pd.DataFrame, oos_setups: pd.DataFrame, probs: np.ndarray, args) -> List[Dict]:
    print(f"\n[{name}] Pure-Model OOS Sweep ({args.eval_start} -> {args.eval_end}, fixed T={args.target}/SL={args.sl}, cooldown={args.cooldown}, NO trailing SL, NO extra filters):")
    print(f"  {'Prob':>5} | {'Trades':>6} | {'W/L':>10} | {'WR%':>6} | {'T/Day':>5} | {'NetPts':>8} | {'GrossPnL':>11} | {'MaxDD':>9} | {'PF':>5} | Gate")
    rows = []
    for thr in [0.00, 0.35, 0.40, 0.45, 0.50, 0.55, 0.60, 0.65]:
        r = _simulate_oos_spot(
            oos_raw, oos_setups, probs, thr,
            target_pts=args.target, sl_pts=args.sl,
            cooldown=args.cooldown, lot_size=args.lot_size,
            eval_start=args.eval_start, eval_end=args.eval_end,
        )
        ok = r["trades"] >= 400 and r["wins"] >= 200 and r["wr"] > 50.0
        flag = "PASS" if ok else "-"
        print(
            f"  {thr:5.2f} | {r['trades']:6d} | {r['wins']:4d}W/{r['losses']:4d}L | {r['wr']:5.2f}% | "
            f"{r['tpd']:5.2f} | {r['net_pts']:+8.2f} | {r['gross_pnl']:+11.2f} | {r['max_dd']:9.2f} | {r['pf']:5.2f} | {flag}"
        )
        r["prob"] = thr
        r["pass_gate"] = ok
        rows.append(r)
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--symbol", default="NIFTY")
    parser.add_argument("--till", default="2026-05-31")
    parser.add_argument("--candles", type=int, default=250000)
    parser.add_argument("--horizon", type=int, default=35)
    parser.add_argument("--target", type=float, default=25.0)
    parser.add_argument("--sl", type=float, default=20.0)
    parser.add_argument("--cooldown", type=int, default=5)
    parser.add_argument("--lot-size", type=int, default=65)
    parser.add_argument("--eval-start", default="2026-06-01")
    parser.add_argument("--eval-end", default="2026-11-30")
    parser.add_argument("--model", choices=["both", "xgboost", "catboost"], default="both")
    args = parser.parse_args()

    print(f"Loading training spot candles for {args.symbol} till {args.till} (up to {args.candles:,} bars)...")
    train_raw = load_spot_candles_till(args.symbol, args.till, args.candles).reset_index(drop=True)
    print(f"Train raw: {len(train_raw):,} bars ({train_raw['timestamp'].iloc[0]} -> {train_raw['timestamp'].iloc[-1]})")

    print("Detecting causal 5-setup candidates (BOS, CHoCH, AMD, VWAP_PB, ORB)...")
    tr_setups = detect_setups(train_raw)
    y_all, end_ts = label_setups(train_raw, tr_setups, horizon=args.horizon, target_pts=args.target, sl_pts=args.sl)
    valid_mask = y_all >= 0
    tr_setups = tr_setups.loc[valid_mask].reset_index(drop=True)
    y_all = y_all.loc[valid_mask].reset_index(drop=True)
    end_ts = end_ts.loc[valid_mask].reset_index(drop=True)

    print(
        f"Train setups: {len(tr_setups):,} | Base Meta-WR={y_all.mean()*100:.2f}% | "
        f"CALL={int((tr_setups['setup_dir']==1).sum()):,} PUT={int((tr_setups['setup_dir']==2).sum()):,}"
    )
    for col in ["is_bos", "is_choch", "is_amd", "is_vwap_pb", "is_orb"]:
        m = tr_setups[col] == 1.0
        print(f"  {col:11s}: n={int(m.sum()):6d} | Base WR={y_all[m].mean()*100:.2f}%")

    tr_idx, va_idx, te_idx, purged_tr, purged_va = _purged_three_way_split(tr_setups, end_ts)
    print(f"Purged 3-way split: Train={len(tr_idx):,} (purged {purged_tr}) | Val={len(va_idx):,} (purged {purged_va}) | HoldoutTest={len(te_idx):,}")

    X = tr_setups[SETUP_FEATURE_COLUMNS].astype(float)
    y = y_all.to_numpy(dtype=int)
    X_tr, y_tr = X.iloc[tr_idx], y[tr_idx]
    X_va, y_va = X.iloc[va_idx], y[va_idx]

    # Load OOS window with warmup bars before eval_start so rolling indicators/EMAs are warm
    warmup_start = (pd.Timestamp(args.eval_start) - pd.Timedelta(days=15)).strftime("%Y-%m-%d")
    print(f"\nLoading OOS spot candles ({warmup_start} -> {args.eval_end}, scoring {args.eval_start} -> {args.eval_end})...")
    oos_raw = load_spot_candles(args.symbol, warmup_start, args.eval_end).reset_index(drop=True)
    oos_setups = detect_setups(oos_raw)
    X_oos = oos_setups[SETUP_FEATURE_COLUMNS].astype(float)
    eval_dates = oos_setups["timestamp"].dt.strftime("%Y-%m-%d")
    n_oos_eval = int(((eval_dates >= args.eval_start) & (eval_dates <= args.eval_end)).sum())
    print(f"OOS setups in {args.eval_start}..{args.eval_end}: {n_oos_eval:,}")

    tag = f"{args.symbol}_t{int(args.target)}_s{int(args.sl)}_h{args.horizon}"

    if args.model in ("both", "xgboost"):
        xgb_model, best_it, best_sc = _train_xgb(X_tr, y_tr, X_va, y_va)
        p_va = xgb_model.predict_proba(X_va)[:, 1]
        val_info = _print_val_summary("XGBOOST", y_va, p_va, best_it, best_sc)
        p_oos = xgb_model.predict_proba(X_oos)[:, 1]
        oos_rows = _print_oos_sweep("XGBOOST", oos_raw, oos_setups, p_oos, args)

        model_path = ARTIFACTS_DIR / f"meta_xgboost_{tag}.joblib"
        joblib.dump(xgb_model, model_path)
        meta_path = ARTIFACTS_DIR / f"meta_xgboost_{tag}_meta.json"
        meta_path.write_text(json.dumps({
            "model": "xgboost", "type": "meta_labeler", "symbol": args.symbol,
            "till": args.till, "horizon": args.horizon, "target_pts": args.target, "sl_pts": args.sl,
            "features": SETUP_FEATURE_COLUMNS, "val": val_info, "oos_sweep": oos_rows,
        }, indent=2))
        print(f"Saved -> {model_path}")

    if args.model in ("both", "catboost"):
        cb_model, best_it, best_sc = _train_catboost(X_tr, y_tr, X_va, y_va)
        p_va = cb_model.predict_proba(X_va)[:, 1]
        val_info = _print_val_summary("CATBOOST", y_va, p_va, best_it, best_sc)
        p_oos = cb_model.predict_proba(X_oos)[:, 1]
        oos_rows = _print_oos_sweep("CATBOOST", oos_raw, oos_setups, p_oos, args)

        model_path = ARTIFACTS_DIR / f"meta_catboost_{tag}.cbm"
        cb_model.save_model(str(model_path))
        meta_path = ARTIFACTS_DIR / f"meta_catboost_{tag}_meta.json"
        meta_path.write_text(json.dumps({
            "model": "catboost", "type": "meta_labeler", "symbol": args.symbol,
            "till": args.till, "horizon": args.horizon, "target_pts": args.target, "sl_pts": args.sl,
            "features": SETUP_FEATURE_COLUMNS, "val": val_info, "oos_sweep": oos_rows,
        }, indent=2))
        print(f"Saved -> {model_path}")


if __name__ == "__main__":
    main()
