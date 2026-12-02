"""
Shared Sync Feature Switches (Single Source of Truth)
=====================================================
Centralized toggle configuration read identically by Paper Trading,
Live Trading, and Backtest Engine.

Phase 1: Aligns all processes by gating every synced behavior behind a switch.
Phase 2: Enables multi-stage tuning/optimization without code edits.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
SWITCHES_JSON_PATH = PROJECT_ROOT / "config" / "sync_switches.json"

DEFAULT_SYNC_SWITCHES: Dict[str, Any] = {
    # 1. Data & Bar Construction
    "d01_continuous_warmup": False,
    "d02_market_structure_lookback_bars": 350,
    "d03_normalize_delta_volume": False,
    "d04_evaluate_gap_bars": False,
    "d04_entry_on_bar_close": True,
    "d05_sanitize_nifty_bars": False,

    # 2. Signal & Strategy Evaluation
    "s01_default_recompute_signals": False,
    "s02_use_nifty_futures_features": False,
    "s03_sensex_unified_prefilters": False,
    "s04_banknifty_unified_routing": False,

    # 3. Strike Selection, Pricing & Slippage
    "p01_smart_strike_in_backtest": False,
    "p02_require_real_data_only": False,
    "p03_unified_tgt_pct": 0.50,
    "p04_gold_options_mode": False,
    "p05_apply_market_slippage": False,

    # 4. Exit & Trailing Stop-Loss
    "e01_crude_gold_tick_trailing": True,
    "e02_sensex_3stage_trailing": False,
    "e03_candle_replay_trail_first": False,
    "e04_nifty_bar_eod_squareoff": False,

    # 5. Capital, Sizing & Risk Controls
    "r01_shared_portfolio_margin": False,
    "r02_sensex_pass_ui_risk_pct": False,
    "r03_unified_2loss_pause_3loss_stop": False,
    "r04_unified_max_trades_per_day": 0,
}


def load_sync_switches(overrides: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """Load shared switches from defaults + config/sync_switches.json + optional overrides."""
    cfg = dict(DEFAULT_SYNC_SWITCHES)
    if SWITCHES_JSON_PATH.exists():
        try:
            raw = json.loads(SWITCHES_JSON_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg.update(raw)
        except Exception:
            pass
    if overrides:
        cfg.update(overrides)
    return cfg


def save_sync_switches(switches: Dict[str, Any]) -> Path:
    """Persist switches to config/sync_switches.json."""
    SWITCHES_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
    merged = dict(DEFAULT_SYNC_SWITCHES)
    merged.update(switches)
    SWITCHES_JSON_PATH.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    return SWITCHES_JSON_PATH
