"""
Shared Trading Rules, Instrument Specs & Risk Safeguard Logic
=============================================================
Single source of truth shared across Live Trading, Paper Trading, and Backtest.
Any change to defaults, instrument specs, AppConfig, or segment_configs here
automatically applies to all three execution engines.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
PAPER_STATE_PATH = PROJECT_ROOT / "data" / "paper_trade_state.json"
LEGACY_PAPER_STATE_PATH = PROJECT_ROOT / "trading_engine" / "data" / "paper_trading_state.json"
LIVE_STATE_PATH = PROJECT_ROOT / "data" / "live_trading_state.json"
LEGACY_LIVE_STATE_PATH = PROJECT_ROOT / "trading_engine" / "data" / "live_trading_state.json"

# Shared defaults (used when not overridden by AppConfig / daemon state / UI params)
DEFAULT_RISK_PCT: float = 7.0
DEFAULT_SL_PCT: float = 0.30
DEFAULT_TGT_PCT: float = 0.50
DEFAULT_LOSS_COOLDOWN_MINS: int = 15
DEFAULT_LOSS_STREAK_PAUSE: int = 2
DEFAULT_LOSS_STREAK_STOP: int = 3

DEFAULT_SEGMENT_RULES: Dict[str, Dict[str, Any]] = {
    "index": {
        "pause_hours": 2.0,
        "loss_streak_pause": 2,
        "loss_streak_stop": 3,
        "max_trades_per_day": 0,
        "dynamic_trade_limit": True,
        "blocked_time_slots": [["09:15", "10:05"]],
    },
    "mcx": {
        "pause_hours": 2.5,
        "loss_streak_pause": 2,
        "loss_streak_stop": 3,
        "max_trades_per_day": 0,
        "dynamic_trade_limit": True,
        "blocked_time_slots": [["09:15", "10:05"]],
    },
    "gold": {
        "pause_hours": 2.0,
        "loss_streak_pause": 2,
        "loss_streak_stop": 3,
        "max_trades_per_day": 0,
        "dynamic_trade_limit": True,
        "blocked_time_slots": [],
    },
}

# Shared instrument specifications (exchange lot sizes & order freeze caps)
INSTRUMENT_SPECS: Dict[str, Dict[str, Any]] = {
    "NIFTY": {"lot_size": 65, "max_lots": 450, "segment": "index"},
    "BANKNIFTY": {"lot_size": 15, "max_lots": 300, "segment": "index"},
    "SENSEX": {"lot_size": 20, "max_lots": 750, "segment": "index"},
    "CRUDEOIL": {"lot_size": 100, "max_lots": 100, "segment": "mcx"},
    "GOLD": {"lot_size": 10, "max_lots": 100, "segment": "gold"},
    "NATURALGAS": {"lot_size": 1250, "max_lots": 100, "segment": "mcx"},
}


def get_instrument_spec(symbol: str) -> Dict[str, Any]:
    sym = str(symbol or "NIFTY").strip().upper()
    return dict(INSTRUMENT_SPECS.get(sym, {"lot_size": 1, "max_lots": 100, "segment": "index"}))


def get_lot_size(symbol: str) -> int:
    return int(get_instrument_spec(symbol)["lot_size"])


def get_max_lots(symbol: str) -> int:
    return int(get_instrument_spec(symbol)["max_lots"])


def get_segment_key(symbol: str) -> str:
    return str(get_instrument_spec(symbol)["segment"])


def parse_blocked_intervals(raw_blocked: Any) -> List[Tuple[str, str]]:
    """Parse blocked time slots from list-of-pairs or 'HH:MM-HH:MM' strings."""
    intervals: List[Tuple[str, str]] = []
    if not raw_blocked or not isinstance(raw_blocked, list):
        return intervals
    for item in raw_blocked:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            s_t = str(item[0]).strip()[:5]
            e_t = str(item[1]).strip()[:5]
            if len(s_t) == 5 and len(e_t) == 5 and s_t < e_t:
                intervals.append((s_t, e_t))
        elif isinstance(item, str) and "-" in item:
            parts = item.split("-", 1)
            s_t = parts[0].strip()[:5]
            e_t = parts[1].strip()[:5]
            if len(s_t) == 5 and len(e_t) == 5 and s_t < e_t:
                intervals.append((s_t, e_t))
    return intervals


def is_time_in_blocked_intervals(dt_or_hm: Any, blocked_intervals: List[Tuple[str, str]]) -> bool:
    """Return True if a datetime or 'HH:MM' string falls inside any [start, end) interval."""
    if not blocked_intervals:
        return False
    hm = dt_or_hm.strftime("%H:%M") if hasattr(dt_or_hm, "strftime") else str(dt_or_hm).strip()[:5]
    return any(start_t <= hm < end_t for start_t, end_t in blocked_intervals)


def _read_segment_cfg_from_state(segment_key: str) -> Dict[str, Any]:
    """Read segment_configs[segment_key] from saved daemon state (Paper first, then Live)."""
    for path in (PAPER_STATE_PATH, LEGACY_PAPER_STATE_PATH, LIVE_STATE_PATH, LEGACY_LIVE_STATE_PATH):
        try:
            if path.exists():
                with open(path, "r") as f:
                    st = json.load(f)
                seg_cfg = (st.get("config", {}) or {}).get("segment_configs", {}).get(segment_key)
                if isinstance(seg_cfg, dict):
                    return seg_cfg
        except Exception:
            continue
    return {}


def load_shared_segment_rules(
    segment_key: str = "index",
    overrides: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Load unified Risk Control & Segment Rules from AppConfig + daemon state + optional overrides.
    Used by Backtest, Paper, and Live so any config change propagates to all three.
    """
    seg_key = str(segment_key or "index").strip().lower()
    seg_defaults = DEFAULT_SEGMENT_RULES.get(seg_key, DEFAULT_SEGMENT_RULES["index"])
    params = overrides or {}

    risk_pct = DEFAULT_RISK_PCT
    loss_streak_pause = int(seg_defaults["loss_streak_pause"])
    loss_streak_stop = int(seg_defaults["loss_streak_stop"])
    cooldown_mins = DEFAULT_LOSS_COOLDOWN_MINS
    pause_hours = float(seg_defaults["pause_hours"])
    max_trades_per_day = int(seg_defaults["max_trades_per_day"])
    dynamic_trade_limit = bool(seg_defaults["dynamic_trade_limit"])
    cfg_blocked = parse_blocked_intervals(seg_defaults["blocked_time_slots"])

    # 1. Global Risk Control from AppConfig
    try:
        from trading_engine.core.app_config import app_config_manager

        app_cfg = app_config_manager.get_config()
        p_cfg = getattr(app_cfg, "paper", None)
        if p_cfg is not None:
            risk_pct = float(getattr(p_cfg, "risk_per_trade_pct", risk_pct) or risk_pct)
            loss_streak_pause = int(
                getattr(p_cfg, "consecutive_losses_for_cooldown", loss_streak_pause) or loss_streak_pause
            )
            cooldown_mins = int(getattr(p_cfg, "loss_cooldown_mins", cooldown_mins) or cooldown_mins)
    except Exception:
        pass

    # 2. Segment Rules from saved daemon state
    seg_cfg = _read_segment_cfg_from_state(seg_key)
    if seg_cfg:
        if seg_cfg.get("pause_hours") is not None:
            pause_hours = float(seg_cfg["pause_hours"])
        if seg_cfg.get("loss_streak_pause") is not None:
            loss_streak_pause = int(seg_cfg["loss_streak_pause"])
        if seg_cfg.get("loss_streak_stop") is not None:
            loss_streak_stop = int(seg_cfg["loss_streak_stop"])
        if seg_cfg.get("max_trades_per_day") is not None:
            max_trades_per_day = int(seg_cfg["max_trades_per_day"])
        if seg_cfg.get("dynamic_trade_limit") is not None:
            dynamic_trade_limit = bool(seg_cfg["dynamic_trade_limit"])
        if "blocked_time_slots" in seg_cfg:
            cfg_blocked = parse_blocked_intervals(seg_cfg.get("blocked_time_slots") or [])

    # Ensure stop threshold is strictly greater than pause threshold unless explicitly set higher
    loss_streak_stop = max(loss_streak_pause + 1, loss_streak_stop)

    # 3. Request / toolbar overrides
    if params.get("riskPerTradePct") is not None:
        risk_pct = float(params["riskPerTradePct"])
    if params.get("maxConsecutiveLosses") is not None:
        loss_streak_pause = int(params["maxConsecutiveLosses"])
        loss_streak_stop = max(loss_streak_pause + 1, loss_streak_stop)
    if params.get("lossStreakStop") is not None:
        loss_streak_stop = int(params["lossStreakStop"])
    if params.get("cooldownMinutes") is not None:
        cooldown_mins = int(params["cooldownMinutes"])
    if params.get("pauseHours") is not None:
        pause_hours = float(params["pauseHours"])

    toolbar_blocked = parse_blocked_intervals(
        params.get("blockedTimeSlots") or params.get("blocked_time_slots") or []
    )
    merged_blocked = list(dict.fromkeys(toolbar_blocked + cfg_blocked))

    return {
        "segment": seg_key,
        "risk_pct": risk_pct,
        "risk_frac": max(0.005, min(0.25, risk_pct / 100.0)),
        "max_consec": max(1, loss_streak_pause),
        "loss_streak_pause": max(1, loss_streak_pause),
        "loss_streak_stop": max(2, loss_streak_stop),
        "cooldown_mins": max(0, cooldown_mins),
        "pause_hours": max(0.0, pause_hours),
        "pause_mins": max(0.0, pause_hours * 60.0),
        "max_trades_per_day": max(0, max_trades_per_day),
        "dynamic_trade_limit": dynamic_trade_limit,
        "blocked_intervals": merged_blocked,
        "blocked_time_slots": [[s, e] for s, e in merged_blocked],
    }


def advance_loss_safeguard_state(
    net_pnl: float,
    ex_dt: datetime,
    consec_losses: int,
    max_consec: int,
    cooldown_mins: int,
    pause_mins: float,
    loss_streak_stop: Optional[int] = None,
) -> Tuple[int, Optional[datetime], bool]:
    """
    Shared loss-streak safeguard transition used by Backtest (and mirrors Live/Paper):
    - Win resets streak to 0.
    - Streak >= loss_streak_stop (default max_consec + 1) -> stop trading for the day.
    - Streak >= max_consec -> enter pause_mins blocking period.
    - Otherwise -> apply cooldown_mins after a single loss.
    """
    if net_pnl > 0:
        return 0, None, False
    consec_losses += 1
    stop_at = int(loss_streak_stop) if loss_streak_stop is not None else (max_consec + 1)
    if consec_losses >= stop_at:
        return consec_losses, None, True
    if consec_losses >= max_consec:
        return consec_losses, ex_dt + timedelta(minutes=pause_mins), False
    if cooldown_mins > 0:
        return consec_losses, ex_dt + timedelta(minutes=cooldown_mins), False
    return consec_losses, None, False


def get_warmup_bar_limits(symbol: str = "NIFTY") -> Tuple[int, int]:
    """
    Shared warmup & bar_history retention limits (D-01) across Paper, Live, and Backtest.
    Returns (bootstrap_bars, max_bar_history):
      - When d01_continuous_warmup=True: (2500, 3000) to match Backtest's 4-7 continuous warmup days.
      - When d01_continuous_warmup=False: (300/500, 1000) legacy daemon limits.
    """
    try:
        from trading_engine.core.sync_switches import is_switch_enabled
        if is_switch_enabled("d01_continuous_warmup", True):
            return 2500, 3000
    except Exception:
        pass
    sym_u = str(symbol or "NIFTY").strip().upper()
    legacy_boot = 500 if sym_u in ("CRUDEOIL", "GOLD", "SENSEX") else 300
    return legacy_boot, 1000


def compute_delta_bar_volume(
    raw_cum_vol: int,
    prev_cum_vol: Optional[int],
    same_session: bool = True,
) -> Tuple[int, int]:
    """
    Shared per-minute delta-volume normalizer (D-03) across Paper, Live, and Backtest.
    Converts cumulative broker day-volume into per-minute delta volume when
    d03_normalize_delta_volume=True. Returns (bar_volume, new_cum_vol).
    """
    vol = max(0, int(raw_cum_vol or 0))
    try:
        from trading_engine.core.sync_switches import is_switch_enabled
        if not is_switch_enabled("d03_normalize_delta_volume", True):
            return vol, vol
    except Exception:
        pass
    if prev_cum_vol is None or not same_session or vol < int(prev_cum_vol):
        return vol, vol
    return max(0, vol - int(prev_cum_vol)), vol


def normalize_cumulative_bar_volumes(bars: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Optional[int]]:
    """
    Converts monotonic cumulative day-volume series (e.g. tick_data max(volume) rollups)
    into per-minute delta volumes when d03_normalize_delta_volume=True.
    Returns (normalized_bars, last_raw_cum_volume).
    """
    if not bars:
        return bars, None
    last_raw_vol = max(0, int(bars[-1].get("volume", 0) or 0))
    try:
        from trading_engine.core.sync_switches import is_switch_enabled
        if not is_switch_enabled("d03_normalize_delta_volume", True):
            return bars, last_raw_vol
    except Exception:
        pass

    # Group by date and check if volumes are monotonically non-decreasing (cumulative)
    prev_date: Optional[str] = None
    prev_raw: Optional[int] = None
    # Detect if any session has >=3 bars and strictly/monotonically increasing volume
    vols = [max(0, int(b.get("volume", 0) or 0)) for b in bars]
    if len(vols) < 2 or max(vols) == 0:
        return bars, last_raw_vol

    non_decreasing = sum(
        1 for i in range(1, len(bars))
        if str(bars[i].get("timestamp", ""))[:10] == str(bars[i - 1].get("timestamp", ""))[:10]
        and vols[i] >= vols[i - 1]
    )
    same_day_pairs = sum(
        1 for i in range(1, len(bars))
        if str(bars[i].get("timestamp", ""))[:10] == str(bars[i - 1].get("timestamp", ""))[:10]
    )
    if same_day_pairs == 0 or (non_decreasing / same_day_pairs) < 0.90:
        return bars, last_raw_vol

    for i, b in enumerate(bars):
        d_str = str(b.get("timestamp", ""))[:10]
        raw_v = vols[i]
        if prev_date != d_str or prev_raw is None or raw_v < prev_raw:
            b["volume"] = 0 if (i == 0 and raw_v > 0 and len(bars) > 1) else raw_v
        else:
            b["volume"] = max(0, raw_v - prev_raw)
        prev_date = d_str
        prev_raw = raw_v
    return bars, last_raw_vol


def sanitize_nifty_bar(
    bar: Dict[str, Any],
    prev_close: Optional[float] = None,
) -> Tuple[Dict[str, Any], bool]:
    """
    Shared NIFTY spot outlier sanitizer (D-05) used by BacktestFeeder, PaperTradeDaemon,
    and LiveTradeDaemon when d05_sanitize_nifty_bars=True.
    Fixes glitch opens (< 23100), corrupt low wicks (< body_min - 50 or 23053.1 floor),
    and ensures high >= max(open, close).
    """
    try:
        from trading_engine.core.sync_switches import is_switch_enabled
        if not is_switch_enabled("d05_sanitize_nifty_bars", True):
            return bar, False
    except Exception:
        pass

    op = float(bar.get("open", 0.0) or 0.0)
    cl = float(bar.get("close", 0.0) or 0.0)
    hi = float(bar.get("high", 0.0) or 0.0)
    lo = float(bar.get("low", 0.0) or 0.0)
    modified = False

    if op < 23100.0 and prev_close is not None and cl > 23100.0:
        op = float(prev_close)
        bar["open"] = op
        modified = True

    body_min = min(op, cl)
    body_max = max(op, cl)
    if lo < (body_min - 50.0) or (lo == 23053.1 and body_min > 23300.0):
        wick = max(0.5, (hi - body_max) * 0.4)
        lo = round(body_min - wick, 2)
        bar["low"] = lo
        modified = True

    if hi < body_max:
        bar["high"] = round(body_max + 0.5, 2)
        modified = True

    return bar, modified


def resolve_recompute_signals(params: Optional[Dict[str, Any]] = None) -> bool:
    """
    Shared resolver for Backtest recompute_signals (S-01).
    Respects explicit caller flags (recomputeSignals / recompute_signals / recompute /
    generateNewCsv / generate_new_csv) if provided; otherwise defaults to
    s01_default_recompute_signals from sync_switches.py.
    """
    p = params or {}
    for k in ("recomputeSignals", "recompute_signals", "recompute", "generateNewCsv", "generate_new_csv"):
        if k in p and p[k] is not None:
            return bool(p[k])
    try:
        from trading_engine.core.sync_switches import is_switch_enabled
        return is_switch_enabled("s01_default_recompute_signals", True)
    except Exception:
        return True


def should_require_real_option_data(execution_mode: str = "PAPER") -> bool:
    """
    Shared P-02 gate:
      - LIVE mode always requires real market quotes (safety).
      - PAPER / BACKTEST read p02_require_real_data_only from sync_switches
        (False = allow Black-Scholes fallback when quotes missing, matching Backtest).
    """
    if str(execution_mode or "").strip().upper() == "LIVE":
        return True
    try:
        from trading_engine.core.sync_switches import is_switch_enabled
        return is_switch_enabled("p02_require_real_data_only", False)
    except Exception:
        return False


def get_market_slippage_per_side(symbol: str, execution_mode: str = "PAPER") -> float:
    """
    Shared P-05 market-order slippage per side (entry ask + slip, exit bid - slip).
    LIVE mode returns 0.0 (real broker fills already reflect market slippage).
    BACKTEST / PAPER read p05_apply_market_slippage from sync_switches:
      - SENSEX: ₹1.50/side
      - NIFTY / others: ₹0.50/side
    """
    if str(execution_mode or "").strip().upper() == "LIVE":
        return 0.0
    try:
        from trading_engine.core.sync_switches import is_switch_enabled
        if not is_switch_enabled("p05_apply_market_slippage", True):
            return 0.0
    except Exception:
        return 0.0
    return 1.50 if "SENSEX" in str(symbol or "").upper() else 0.50


def apply_entry_slippage_to_plan(
    symbol: str,
    est_prem: float,
    target_px: float,
    sl_px: float,
    execution_mode: str = "PAPER",
) -> Tuple[float, float, float]:
    """Apply entry-side market slippage uniformly to fill, target, and SL prices."""
    slip = get_market_slippage_per_side(symbol, execution_mode)
    return (
        round(float(est_prem) + slip, 2),
        round(float(target_px) + slip, 2),
        round(max(0.05, float(sl_px) + slip), 2),
    )


def get_concurrency_key(symbol: str) -> str:
    """
    Shared R-01 concurrency lock key:
      - When r01_shared_portfolio_margin=True: per-symbol key ('NIFTY', 'SENSEX', 'BANKNIFTY', ...)
        allowing concurrent NIFTY + SENSEX positions (matching _run_multi_symbol_backtest).
      - When r01_shared_portfolio_margin=False: legacy segment key ('equity', 'commodity', 'gold').
    """
    sym_u = str(symbol or "NIFTY").strip().upper()
    try:
        from trading_engine.core.sync_switches import is_switch_enabled
        if is_switch_enabled("r01_shared_portfolio_margin", True):
            if "SENSEX" in sym_u or "BSESEN" in sym_u:
                return "sensex"
            if "BANKNIFTY" in sym_u:
                return "banknifty"
            if sym_u in ("CRUDEOIL", "CRUDE", "NATURALGAS", "NATGAS"):
                return "commodity"
            if sym_u in ("GOLD", "GOLDM", "SILVER", "SILVERM"):
                return "gold"
            return "equity"
    except Exception:
        pass
    if sym_u in ("GOLD", "GOLDM", "SILVER", "SILVERM"):
        return "gold"
    if sym_u in ("CRUDEOIL", "CRUDE", "NATURALGAS", "NATGAS"):
        return "commodity"
    return "equity"


def advance_legacy_trailing_ladder(
    pos: Dict[str, Any],
    price_high: float,
    price_low: float,
    cfg: Any,
) -> None:
    """
    Shared L-01 trailing ladder (be_active + lock_active) used identically by
    PaperAdapter.update_tick and BacktestAdapter.update_position.
    """
    if not getattr(cfg, "use_trailing_ladder", False):
        return
    side = pos["side"]
    entry_px = pos["entry_price"]
    atr = pos["entry_atr"]
    if side == "CE":
        if not pos["be_active"] and price_high >= pos["be_trigger"]:
            pos["be_active"] = True
            pos["current_sl"] = max(pos["current_sl"], entry_px + cfg.be_lock_amt_mult * atr)
        if not pos["lock_active"] and price_high >= pos["lock_trigger"]:
            pos["lock_active"] = True
            pos["current_sl"] = max(pos["current_sl"], entry_px + cfg.profit_lock_amt * atr)
    else:
        if not pos["be_active"] and price_low <= pos["be_trigger"]:
            pos["be_active"] = True
            pos["current_sl"] = min(pos["current_sl"], entry_px - cfg.be_lock_amt_mult * atr)
        if not pos["lock_active"] and price_low <= pos["lock_trigger"]:
            pos["lock_active"] = True
            pos["current_sl"] = min(pos["current_sl"], entry_px - cfg.profit_lock_amt * atr)
