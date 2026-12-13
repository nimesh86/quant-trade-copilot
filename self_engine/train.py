"""CLI Training Engine for XGBoost and CatBoost with 3-way split, label purging, and calibration."""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path
from typing import Dict, Tuple

import joblib
import numpy as np
import pandas as pd
from sklearn.metrics import accuracy_score, classification_report, precision_recall_fscore_support
from sklearn.utils.class_weight import compute_sample_weight

from self_engine.data_loader import load_spot_candles_till
from self_engine.features import FEATURE_COLUMNS, build_features, create_labels_with_meta

DEFAULT_ARTIFACTS_DIR = Path(__file__).resolve().parent / "artifacts"


def _prepare_dataset(
    symbol: str,
    till_date: str,
    n_candles: int,
    horizon: int,
    min_move: float,
    sl_move: float = 20.0,
) -> Tuple[pd.DataFrame, pd.Series, pd.DataFrame, pd.Series, dict]:
    raw_df = load_spot_candles_till(symbol, till_date, n_candles + 1000)
    if raw_df.empty:
        raise RuntimeError(f"No 1-minute candles found for {symbol} up to {till_date}")

    feat_df = build_features(raw_df)
    labels, label_end_ts, ambig_stats = create_labels_with_meta(
        feat_df, horizon=horizon, min_move=min_move, sl_move=sl_move
    )

    valid_mask = labels >= 0
    feat_df = feat_df.loc[valid_mask].reset_index(drop=True)
    y = labels.loc[valid_mask].reset_index(drop=True)
    end_ts = label_end_ts.loc[valid_mask].reset_index(drop=True)

    if len(feat_df) > n_candles:
        feat_df = feat_df.iloc[-n_candles:].reset_index(drop=True)
        y = y.iloc[-n_candles:].reset_index(drop=True)
        end_ts = end_ts.iloc[-n_candles:].reset_index(drop=True)

    X = feat_df[FEATURE_COLUMNS].copy()
    return X, y, feat_df, end_ts, ambig_stats


def train_xgboost(
    X_train: pd.DataFrame,
    y_train: pd.Series,
    X_val: pd.DataFrame,
    y_val: pd.Series,
    n_estimators: int = 450,
    max_depth: int = 4,
    learning_rate: float = 0.04,
    class_weight: str = "none",
    early_stopping_rounds: int = 40,
):
    from xgboost import XGBClassifier

    sw = compute_sample_weight("balanced", y_train) if class_weight == "balanced" else None
    has_val = len(X_val) > 0
    model = XGBClassifier(
        n_estimators=n_estimators,
        max_depth=max_depth,
        learning_rate=learning_rate,
        min_child_weight=50,
        reg_lambda=5.0,
        subsample=0.8,
        colsample_bytree=0.8,
        objective="multi:softprob",
        num_class=3,
        eval_metric="mlogloss",
        early_stopping_rounds=early_stopping_rounds if has_val else None,
        random_state=42,
        n_jobs=4,
    )
    model.fit(
        X_train,
        y_train,
        sample_weight=sw,
        eval_set=[(X_val, y_val)] if has_val else None,
        verbose=False,
    )
    return model


def train_catboost(
    X_train: pd.DataFrame,
    y_train: pd.Series,
    X_val: pd.DataFrame,
    y_val: pd.Series,
    iterations: int = 600,
    depth: int = 5,
    learning_rate: float = 0.05,
    class_weight: str = "none",
):
    from catboost import CatBoostClassifier

    model = CatBoostClassifier(
        iterations=iterations,
        depth=depth,
        learning_rate=learning_rate,
        l2_leaf_reg=8.0,
        loss_function="MultiClass",
        auto_class_weights="Balanced" if class_weight == "balanced" else None,
        random_seed=42,
        verbose=False,
        thread_count=4,
    )
    if len(X_val) > 0:
        model.fit(X_train, y_train, eval_set=(X_val, y_val), use_best_model=True)
    else:
        model.fit(X_train, y_train)
    return model


def _format_min_move(min_move: float) -> str:
    return str(int(min_move)) if float(min_move).is_integer() else str(min_move).replace(".", "p")


def _save_model_and_meta(
    model_type: str,
    model,
    symbol: str,
    out_dir: Path,
    meta: Dict,
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    sym_clean = symbol.upper().strip()
    till_tag = str(meta.get("till_date", "")).replace("-", "")
    candles_tag = int(meta.get("requested_candles", meta.get("total_bars", 0)))
    horizon_tag = int(meta.get("horizon", 30))
    move_tag = _format_min_move(float(meta.get("min_move", 35.0)))
    sl_tag = _format_min_move(float(meta.get("sl_move", 20.0)))
    stem = f"{model_type}_{sym_clean}_till{till_tag}_c{candles_tag}_h{horizon_tag}_t{move_tag}_s{sl_tag}"

    if model_type == "xgboost":
        model_path = out_dir / f"{stem}.joblib"
        joblib.dump(model, model_path)
    elif model_type == "catboost":
        model_path = out_dir / f"{stem}.cbm"
        model.save_model(str(model_path))
    else:
        raise ValueError(f"Unsupported model_type: {model_type}")

    meta["model_filename"] = model_path.name
    meta_path = out_dir / f"{stem}_meta.json"
    meta_path.write_text(json.dumps(meta, indent=2))
    return model_path


def _evaluate_split(model, X_eval: pd.DataFrame, y_eval: pd.Series, split_name: str) -> Dict:
    n_eval = len(X_eval)
    if n_eval == 0:
        return {}
    preds = np.asarray(model.predict(X_eval)).ravel()
    probs = model.predict_proba(X_eval)
    acc = float(accuracy_score(y_eval, preds))
    y_np = y_eval.to_numpy()
    p_call, p_put = probs[:, 1], probs[:, 2]

    prec, rec, _, _ = precision_recall_fscore_support(y_np, preds, labels=[0, 1, 2], zero_division=0)
    print(f"\n--- {split_name} Evaluation ({n_eval:,} untouched bars) ---")
    print(f"  Overall Accuracy: {acc*100:.2f}% | Min Class Prec: {np.min(prec)*100:.2f}% | CALL/PUT Bias Gap: {abs(rec[1]-rec[2])*100:.2f}%")
    print(classification_report(y_np, preds, target_names=["FLAT", "CALL", "PUT"], zero_division=0))

    # Threshold-wise directional precision, counts, and coverage
    print("  Threshold   | CALL Prec (Sigs)     | PUT Prec (Sigs)      | Combined Prec (Sigs) | Coverage")
    thr_stats = {}
    for thr in (0.40, 0.45, 0.48, 0.55):
        c_mask = (p_call >= thr) & (p_call > p_put + 0.05)
        p_mask = (p_put >= thr) & (p_put > p_call + 0.05)
        both_mask = c_mask | p_mask
        c_cnt, p_cnt, b_cnt = int(np.sum(c_mask)), int(np.sum(p_mask)), int(np.sum(both_mask))
        c_prec = float(np.mean(y_np[c_mask] == 1)) if c_cnt > 0 else float("nan")
        p_prec = float(np.mean(y_np[p_mask] == 2)) if p_cnt > 0 else float("nan")
        b_prec = float(np.mean(np.where(c_mask[both_mask], 1, 2) == y_np[both_mask])) if b_cnt > 0 else float("nan")
        cov = b_cnt / n_eval * 100.0
        fmt_p = lambda v: f"{v*100:5.2f}%" if not np.isnan(v) else "  N/A "
        print(f"  P >= {thr:.2f}  | {fmt_p(c_prec)} ({c_cnt:5d})     | {fmt_p(p_prec)} ({p_cnt:5d})     | {fmt_p(b_prec)} ({b_cnt:5d})     | {cov:5.2f}%")
        thr_stats[f"{thr:.2f}"] = {
            "call_prec": round(c_prec, 4) if not np.isnan(c_prec) else None,
            "call_sigs": c_cnt,
            "put_prec": round(p_prec, 4) if not np.isnan(p_prec) else None,
            "put_sigs": p_cnt,
            "combined_prec": round(b_prec, 4) if not np.isnan(b_prec) else None,
            "combined_sigs": b_cnt,
            "coverage_pct": round(cov, 2),
        }

    # Probability Calibration for directional signals (P_dir > P_opp + 0.05)
    print("\n  Probability Calibration (Directional Signals):")
    max_dir_p = np.maximum(p_call, p_put)
    dir_cls = np.where(p_call >= p_put, 1, 2)
    dir_lead = np.abs(p_call - p_put) > 0.05
    cal_buckets = []
    for lo, hi in ((0.35, 0.40), (0.40, 0.45), (0.45, 0.50), (0.50, 0.55), (0.55, 1.01)):
        bm = dir_lead & (max_dir_p >= lo) & (max_dir_p < hi)
        cnt = int(np.sum(bm))
        if cnt > 0:
            pred_avg = float(np.mean(max_dir_p[bm]))
            actual_acc = float(np.mean(dir_cls[bm] == y_np[bm]))
            print(f"    [{lo:.2f}, {min(hi, 1.0):.2f}): Pred={pred_avg*100:5.2f}% vs Actual={actual_acc*100:5.2f}% ({cnt:5d} sigs)")
            cal_buckets.append({"range": f"{lo:.2f}-{min(hi,1.0):.2f}", "pred_avg": round(pred_avg, 4), "actual": round(actual_acc, 4), "count": cnt})

    return {
        "accuracy": round(acc, 4),
        "min_class_precision": round(float(np.min(prec)), 4),
        "call_put_recall_gap": round(float(abs(rec[1] - rec[2])), 4),
        "thresholds": thr_stats,
        "calibration": cal_buckets,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Train XGBoost or CatBoost on N 1-minute candles with 3-way purged split")
    parser.add_argument("--model", choices=["xgboost", "catboost", "both"], required=True, help="Model to train")
    parser.add_argument("--symbol", default="NIFTY", help="Spot symbol (default: NIFTY)")
    parser.add_argument("--till", required=True, help="Till date YYYY-MM-DD (inclusive)")
    parser.add_argument("--candles", type=int, required=True, help="Number of 1-minute candles to train on")
    parser.add_argument("--horizon", type=int, default=30, help="Forward horizon in 1-min bars (default: 30)")
    parser.add_argument("--min-move", type=float, default=35.0, help="Triple-barrier target spot pts (default: 35.0)")
    parser.add_argument("--sl-move", type=float, default=20.0, help="Triple-barrier stop-loss spot pts (default: 20.0)")
    parser.add_argument("--val-split", type=float, default=0.15, help="Chronological validation fraction (default: 0.15)")
    parser.add_argument("--test-split", type=float, default=0.15, help="Chronological untouched final test fraction (default: 0.15)")
    parser.add_argument("--class-weight", choices=["none", "balanced"], default="none", help="Class weighting (default: none)")
    parser.add_argument("--eval-test", action="store_true", help="Evaluate on untouched Final Test split (use only after Val selection)")
    parser.add_argument("--out-dir", default=str(DEFAULT_ARTIFACTS_DIR), help="Directory to save trained models")
    args = parser.parse_args()

    print(f"Loading last {args.candles:,} 1-minute candles for {args.symbol} till {args.till} (Triple-Barrier h={args.horizon}, T={args.min_move}, SL={args.sl_move}, cw={args.class_weight})...")
    X, y, feat_df, end_ts, ambig_stats = _prepare_dataset(
        args.symbol, args.till, args.candles, args.horizon, args.min_move, args.sl_move
    )
    n_total = len(X)
    first_ts = str(feat_df["timestamp"].iloc[0])
    last_ts = str(feat_df["timestamp"].iloc[-1])
    counts = y.value_counts().to_dict()
    print(f"Dataset ready: {n_total:,} bars ({first_ts} -> {last_ts}) | FLAT(0)={counts.get(0,0):,}, CALL(1)={counts.get(1,0):,}, PUT(2)={counts.get(2,0):,}")
    print(f"Label Ambiguity (same-bar Target+SL touch): CALL={ambig_stats['call_same_bar_ambig']:,}, PUT={ambig_stats['put_same_bar_ambig']:,}, Any={ambig_stats['any_ambig_pct']:.3f}%")

    # 3-way chronological split with timestamp-based label purging
    test_n = int(n_total * args.test_split) if args.test_split > 0 else 0
    val_n = int(n_total * args.val_split) if args.val_split > 0 else 0
    train_end = n_total - val_n - test_n
    val_end = n_total - test_n

    ts_col = feat_df["timestamp"]
    val_start_ts = ts_col.iloc[train_end] if val_n > 0 else ts_col.iloc[val_end]
    test_start_ts = ts_col.iloc[val_end] if test_n > 0 else None

    train_mask = (ts_col < val_start_ts) & (end_ts < val_start_ts)
    purged_train = int((ts_col < val_start_ts).sum() - train_mask.sum())

    if val_n > 0 and test_start_ts is not None:
        val_mask = (ts_col >= val_start_ts) & (ts_col < test_start_ts) & (end_ts < test_start_ts)
        purged_val = int(((ts_col >= val_start_ts) & (ts_col < test_start_ts)).sum() - val_mask.sum())
    elif val_n > 0:
        val_mask = ts_col >= val_start_ts
        purged_val = 0
    else:
        val_mask = pd.Series(False, index=feat_df.index)
        purged_val = 0

    test_mask = (ts_col >= test_start_ts) if test_start_ts is not None else pd.Series(False, index=feat_df.index)

    X_train, y_train = X.loc[train_mask], y.loc[train_mask]
    X_val, y_val = X.loc[val_mask], y.loc[val_mask]
    X_test, y_test = X.loc[test_mask], y.loc[test_mask]
    print(f"Purged 3-way split: Train={len(X_train):,} (purged {purged_train}) | Val={len(X_val):,} (purged {purged_val}) | Final Test={len(X_test):,}")

    models_to_train = ["xgboost", "catboost"] if args.model == "both" else [args.model]
    out_dir = Path(args.out_dir)

    for mtype in models_to_train:
        print(f"\n==================== TRAINING {mtype.upper()} ====================")
        if mtype == "xgboost":
            model = train_xgboost(X_train, y_train, X_val, y_val, class_weight=args.class_weight)
            importances = dict(zip(FEATURE_COLUMNS, model.feature_importances_.tolist()))
            best_iter = getattr(model, "best_iteration", None)
            best_score = getattr(model, "best_score", None)
        else:
            model = train_catboost(X_train, y_train, X_val, y_val, class_weight=args.class_weight)
            importances = dict(zip(FEATURE_COLUMNS, model.get_feature_importance().tolist()))
            best_iter = model.get_best_iteration() if len(X_val) > 0 else None
            best_score = model.get_best_score() if len(X_val) > 0 else None

        train_acc = float(accuracy_score(y_train, model.predict(X_train)))
        val_acc = float(accuracy_score(y_val, model.predict(X_val))) if len(X_val) > 0 else float("nan")
        gap = train_acc - val_acc if not np.isnan(val_acc) else float("nan")
        print(f"{mtype.upper()} Train Acc: {train_acc*100:.2f}% | Val Acc: {val_acc*100:.2f}% | Train-Val Gap: {gap*100:.2f}% | best_iteration={best_iter} | best_score={best_score}")

        val_metrics = _evaluate_split(model, X_val, y_val, "VALIDATION (for tuning/selection)") if len(X_val) > 0 else {}
        test_metrics = _evaluate_split(model, X_test, y_test, "FINAL UNTOUCHED TEST") if (args.eval_test and len(X_test) > 0) else {}
        if not args.eval_test and len(X_test) > 0:
            print(f"\n[Test Holdout Preserved] {len(X_test):,} Final Test bars kept untouched (pass --eval-test for one-time final evaluation).")

        top_feats = sorted(importances.items(), key=lambda kv: kv[1], reverse=True)[:8]
        print("\nTop features:", ", ".join(f"{k}={v:.3f}" for k, v in top_feats))

        rep_metrics = test_metrics if test_metrics else val_metrics
        hc55 = rep_metrics.get("thresholds", {}).get("0.55", {}).get("combined_prec")
        hc48 = rep_metrics.get("thresholds", {}).get("0.48", {}).get("combined_prec")
        meta = {
            "model_type": mtype,
            "symbol": args.symbol.upper(),
            "till_date": args.till,
            "requested_candles": int(args.candles),
            "actual_start": first_ts,
            "actual_end": last_ts,
            "horizon": args.horizon,
            "min_move": args.min_move,
            "sl_move": args.sl_move,
            "class_weight": args.class_weight,
            "best_iteration": int(best_iter) if best_iter is not None else None,
            "best_score": best_score if isinstance(best_score, (int, float, dict)) else None,
            "total_bars": int(n_total),
            "train_bars": int(len(X_train)),
            "val_bars": int(len(X_val)),
            "test_bars": int(len(X_test)),
            "purged_train": purged_train,
            "purged_val": purged_val,
            "ambiguity_stats": ambig_stats,
            "train_accuracy": round(train_acc, 4),
            "val_accuracy": round(val_acc, 4) if not np.isnan(val_acc) else None,
            "val_metrics": val_metrics,
            "test_metrics": test_metrics,
            "scorecard": {
                "high_conf_048_precision": hc48,
                "high_conf_055_precision": hc55,
            },
            "features": FEATURE_COLUMNS,
            "trained_at": datetime.now().isoformat(timespec="seconds"),
        }
        saved_path = _save_model_and_meta(mtype, model, args.symbol, out_dir, meta)
        print(f"Saved {mtype.upper()} model -> {saved_path}")


if __name__ == "__main__":
    main()
