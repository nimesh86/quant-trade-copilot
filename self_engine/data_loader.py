"""Data loader for local 1-minute spot candles and TimescaleDB (via SSH tunnel)."""

from __future__ import annotations

import os
import re
import socket
import warnings
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional, Tuple

import numpy as np
import pandas as pd
import psycopg2
from dotenv import dotenv_values

warnings.filterwarnings("ignore", message=".*pandas only supports SQLAlchemy connectable.*")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = Path(__file__).resolve().parent / "cache"
SPOT_CACHE_DIR = CACHE_DIR / "spot"
OPT_BARS_CACHE_DIR = CACHE_DIR / "options"
OPT_LOOKUP_CACHE_DIR = CACHE_DIR / "opt_lookup"
LOCAL_NIFTY_CSV = (
    PROJECT_ROOT / "trading_engine" / "ai" / "kronos_src" / "finetune_csv" / "data" / "nifty_1min.csv"
)


def _port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def get_db_url() -> str:
    """Resolve DATABASE_URL, preferring the VPS SSH tunnel on localhost:15432."""
    env_vals = dotenv_values(PROJECT_ROOT / ".env")
    raw_url = os.environ.get("DATABASE_URL") or env_vals.get("DATABASE_URL") or ""
    if not raw_url:
        raise RuntimeError("DATABASE_URL not found in environment or .env")
    if _port_open("127.0.0.1", 15432):
        return raw_url.replace(":5432/", ":15432/")
    return raw_url


def get_connection():
    # A missing SSH tunnel should fail promptly instead of holding up background
    # history loading indefinitely.
    return psycopg2.connect(get_db_url(), connect_timeout=5)


def _load_local_nifty_csv(start_date: str, end_date: str) -> pd.DataFrame:
    if not LOCAL_NIFTY_CSV.exists() or start_date > "2026-10-19":
        return pd.DataFrame()
    df = pd.read_csv(LOCAL_NIFTY_CSV)
    ts_col = "timestamps" if "timestamps" in df.columns else "timestamp"
    df["timestamp"] = pd.to_datetime(df[ts_col])
    mask = (df["timestamp"] >= pd.Timestamp(f"{start_date} 00:00:00")) & (
        df["timestamp"] <= pd.Timestamp(f"{end_date} 23:59:59")
    )
    df = df.loc[mask, ["timestamp", "open", "high", "low", "close", "volume"]].copy()
    return df


def _safe_name(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]+", "_", name).strip("_")


def _load_db_spot_candles(symbol: str, start_date: str, end_date: str) -> pd.DataFrame:
    sym_u = symbol.upper().strip()
    today_str = datetime.now().strftime("%Y-%m-%d")
    SPOT_CACHE_DIR.mkdir(parents=True, exist_ok=True)

    all_days = [d.strftime("%Y-%m-%d") for d in pd.date_range(start_date, end_date, freq="D")]
    cached_frames = []
    missing_days = []
    for d_str in all_days:
        cpath = SPOT_CACHE_DIR / f"{sym_u}_{d_str}.pkl"
        if d_str < today_str and cpath.exists():
            try:
                cached_frames.append(pd.read_pickle(cpath))
                continue
            except Exception:
                pass
        missing_days.append(d_str)

    if missing_days:
        fetch_start = missing_days[0]
        fetch_end = missing_days[-1]
        ts_start = f"{fetch_start} 09:15:00+05:30"
        ts_end = f"{fetch_end} 15:30:00+05:30"

        conn = get_connection()
        try:
            q_min = """
                SELECT (timestamp AT TIME ZONE 'Asia/Kolkata') AS timestamp,
                       open, high, low, close, COALESCE(volume, 0) AS volume
                FROM minute_candles
                WHERE symbol = %s
                  AND timestamp >= %s::timestamptz
                  AND timestamp <= %s::timestamptz
                ORDER BY timestamp
            """
            df_min = pd.read_sql(q_min, conn, params=(sym_u, ts_start, ts_end))

            q_tick = """
                SELECT (time_bucket('1 minute', timestamp) AT TIME ZONE 'Asia/Kolkata') AS timestamp,
                       FIRST(price, timestamp) AS open,
                       MAX(price) AS high,
                       MIN(price) AS low,
                       LAST(price, timestamp) AS close,
                       COALESCE(SUM(volume), 0) AS volume
                FROM tick_data
                WHERE symbol = %s
                  AND price > 100
                  AND timestamp >= %s::timestamptz
                  AND timestamp <= %s::timestamptz
                GROUP BY 1
                ORDER BY 1
            """
            df_tick = pd.read_sql(q_tick, conn, params=(sym_u, ts_start, ts_end))
        finally:
            conn.close()

        fetched_parts = [f for f in (df_min, df_tick) if not f.empty]
        if fetched_parts:
            fetched = pd.concat(fetched_parts, ignore_index=True)
            fetched["timestamp"] = pd.to_datetime(fetched["timestamp"]).dt.tz_localize(None)
            fetched = fetched.drop_duplicates(subset=["timestamp"], keep="first")
            fetched["_d"] = fetched["timestamp"].dt.strftime("%Y-%m-%d")
            missing_set = set(missing_days)
            for d_str, grp in fetched.groupby("_d"):
                if d_str not in missing_set:
                    continue
                day_df = grp.drop(columns=["_d"]).reset_index(drop=True)
                cached_frames.append(day_df)
                if d_str < today_str and not day_df.empty:
                    day_df.to_pickle(SPOT_CACHE_DIR / f"{sym_u}_{d_str}.pkl")

    if not cached_frames:
        return pd.DataFrame()
    combined = pd.concat(cached_frames, ignore_index=True)
    combined["timestamp"] = pd.to_datetime(combined["timestamp"])
    combined = combined.drop_duplicates(subset=["timestamp"], keep="first")
    return combined


def _sanitize_candles(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    df = df.sort_values("timestamp").reset_index(drop=True)
    for col in ("open", "high", "low", "close"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
    df = df.dropna(subset=["open", "high", "low", "close"])
    df = df[df["close"] > 100.0].copy()

    # Keep regular NSE/BSE cash hours 09:15..15:29
    hm = df["timestamp"].dt.strftime("%H:%M")
    df = df[(hm >= "09:15") & (hm <= "15:29")].reset_index(drop=True)

    # Remove single-bar spike glitches (>2% jump that immediately reverts)
    if len(df) >= 3:
        closes = df["close"].to_numpy(dtype=float)
        keep = np.ones(len(df), dtype=bool)
        for i in range(1, len(closes) - 1):
            prev_c, cur_c, next_c = closes[i - 1], closes[i], closes[i + 1]
            if prev_c > 0 and abs(cur_c - prev_c) / prev_c > 0.02 and abs(next_c - prev_c) / prev_c < 0.005:
                keep[i] = False
        df = df.loc[keep].reset_index(drop=True)
    return df


def load_spot_candles(symbol: str, start_date: str, end_date: str) -> pd.DataFrame:
    """Load clean 1-minute spot candles across [start_date, end_date] inclusive."""
    sym_u = symbol.upper().strip()
    frames = []

    if sym_u == "NIFTY" and start_date <= "2026-10-19":
        csv_df = _load_local_nifty_csv(start_date, min(end_date, "2026-10-19"))
        if not csv_df.empty:
            frames.append(csv_df)

    if end_date >= "2026-10-20":
        db_start = max(start_date, "2026-10-20") if frames else start_date
        db_df = _load_db_spot_candles(sym_u, db_start, end_date)
        if not db_df.empty:
            frames.append(db_df)

    if not frames:
        return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])

    out = pd.concat(frames, ignore_index=True)
    out["timestamp"] = pd.to_datetime(out["timestamp"]).dt.tz_localize(None)
    out = out.drop_duplicates(subset=["timestamp"], keep="last")
    return _sanitize_candles(out)


def load_spot_candles_till(symbol: str, till_date: str, n_candles: int) -> pd.DataFrame:
    """Load the most recent `n_candles` 1-minute spot candles up to and including `till_date`."""
    if n_candles <= 0:
        raise ValueError("--candles must be a positive integer")

    till_ts = pd.Timestamp(till_date)
    # ~375 bars per trading day; add buffer for weekends/holidays + indicator warmup
    est_trading_days = max(5, (n_candles // 300) + 10)
    est_calendar_days = int(est_trading_days * 1.6) + 15
    start_date = (till_ts - pd.Timedelta(days=est_calendar_days)).strftime("%Y-%m-%d")

    df = load_spot_candles(symbol, start_date, till_date)
    if len(df) < n_candles:
        # Widen lookback to earliest available data if initial window was too short
        fallback_start = "2023-09-14" if symbol.upper().strip() == "NIFTY" else (
            till_ts - pd.Timedelta(days=est_calendar_days * 3)
        ).strftime("%Y-%m-%d")
        if fallback_start < start_date:
            df = load_spot_candles(symbol, fallback_start, till_date)

    if len(df) > n_candles:
        df = df.tail(n_candles).reset_index(drop=True)
    return df


_LOOKUP_MEM: Dict[Tuple[str, str], Dict[Tuple[str, float, str], Optional[Tuple[str, float, float]]]] = {}
_LOOKUP_DIRTY: set = set()


def _get_lookup_cache(underlying: str, trade_date: str) -> Dict[Tuple[str, float, str], Optional[Tuple[str, float, float]]]:
    key = (underlying.upper(), trade_date)
    if key in _LOOKUP_MEM:
        return _LOOKUP_MEM[key]
    OPT_LOOKUP_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cpath = OPT_LOOKUP_CACHE_DIR / f"{key[0]}_{trade_date}.pkl"
    if cpath.exists():
        try:
            _LOOKUP_MEM[key] = pd.read_pickle(cpath)
            return _LOOKUP_MEM[key]
        except Exception:
            pass
    _LOOKUP_MEM[key] = {}
    return _LOOKUP_MEM[key]


def flush_option_lookup_cache() -> None:
    today_str = datetime.now().strftime("%Y-%m-%d")
    OPT_LOOKUP_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    for key in list(_LOOKUP_DIRTY):
        underlying, trade_date = key
        if trade_date < today_str and key in _LOOKUP_MEM:
            pd.to_pickle(_LOOKUP_MEM[key], OPT_LOOKUP_CACHE_DIR / f"{underlying}_{trade_date}.pkl")
    _LOOKUP_DIRTY.clear()


def lookup_atm_option_contract(
    conn_or_getter, underlying: str, entry_ts: pd.Timestamp, spot_price: float, direction: str
) -> Optional[Tuple[str, float, float]]:
    """Find nearest ATM CE/PE contract & entry LTP from option_chain (with local disk cache)."""
    opt_type = "CE" if direction == "CALL" else "PE"
    step = 50.0 if underlying.upper() == "NIFTY" else 100.0
    atm_strike = float(round(spot_price / step) * step)
    trade_date = entry_ts.strftime("%Y-%m-%d")
    ts_key = (entry_ts.strftime("%Y-%m-%d %H:%M:%S"), atm_strike, opt_type)

    lcache = _get_lookup_cache(underlying, trade_date)
    if ts_key in lcache:
        return lcache[ts_key]

    conn = conn_or_getter() if callable(conn_or_getter) else conn_or_getter
    ts_str = entry_ts.strftime("%Y-%m-%d %H:%M:%S+05:30")
    q = """
        SELECT symbol, strike, ltp
        FROM option_chain
        WHERE underlying = %s
          AND option_type = %s
          AND expiry >= %s::date
          AND timestamp BETWEEN (%s::timestamptz - interval '2 minutes')
                            AND (%s::timestamptz + interval '2 minutes')
          AND ABS(strike - %s) <= %s
          AND ltp > 5.0
        ORDER BY expiry ASC, ABS(strike - %s) ASC, ABS(EXTRACT(EPOCH FROM (timestamp - %s::timestamptz))) ASC
        LIMIT 1
    """
    with conn.cursor() as cur:
        cur.execute(q, (underlying.upper(), opt_type, trade_date, ts_str, ts_str, atm_strike, step, atm_strike, ts_str))
        row = cur.fetchone()
    res = (str(row[0]), float(row[1]), float(row[2])) if row else None
    lcache[ts_key] = res
    _LOOKUP_DIRTY.add((underlying.upper(), trade_date))
    return res


def load_option_day_bars(conn_or_getter, contract_symbol: str, trade_date: str) -> pd.DataFrame:
    """Load 1-minute option bars for a contract on trade_date (with local disk cache)."""
    today_str = datetime.now().strftime("%Y-%m-%d")
    OPT_BARS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cpath = OPT_BARS_CACHE_DIR / f"{_safe_name(contract_symbol)}_{trade_date}.pkl"
    if trade_date < today_str and cpath.exists():
        try:
            return pd.read_pickle(cpath)
        except Exception:
            pass

    conn = conn_or_getter() if callable(conn_or_getter) else conn_or_getter
    ts_start = f"{trade_date} 09:15:00+05:30"
    ts_end = f"{trade_date} 15:30:00+05:30"
    q_omc = """
        SELECT (timestamp AT TIME ZONE 'Asia/Kolkata') AS timestamp, open, high, low, close
        FROM option_minute_candles
        WHERE symbol = %s
          AND timestamp >= %s::timestamptz
          AND timestamp <= %s::timestamptz
          AND NOT (COALESCE(volume, 0) = 1000 AND COALESCE(oi, 0) = 10000)
        ORDER BY timestamp
    """
    df = pd.read_sql(q_omc, conn, params=(contract_symbol, ts_start, ts_end))
    if df.empty:
        q_oc = """
            SELECT (time_bucket('1 minute', timestamp) AT TIME ZONE 'Asia/Kolkata') AS timestamp,
                   FIRST(ltp, timestamp) AS open,
                   MAX(ltp) AS high,
                   MIN(ltp) AS low,
                   LAST(ltp, timestamp) AS close
            FROM option_chain
            WHERE symbol = %s AND timestamp >= %s::timestamptz AND timestamp <= %s::timestamptz AND ltp > 0
            GROUP BY 1
            ORDER BY 1
        """
        df = pd.read_sql(q_oc, conn, params=(contract_symbol, ts_start, ts_end))
    if not df.empty:
        df["timestamp"] = pd.to_datetime(df["timestamp"]).dt.tz_localize(None)
        if trade_date < today_str:
            df.to_pickle(cpath)
    return df
