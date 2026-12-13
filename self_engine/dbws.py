"""Historical database feed packets used by /ws/dbws and paper simulation."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Iterator

import pandas as pd

from self_engine.data_loader import get_connection, load_spot_candles


def load_dbws_packets(trade_date: str, start_time: str = "09:15", end_time: str = "15:30") -> tuple[list[Dict[str, Any]], list[Dict[str, Any]]]:
    """Load one session of spot bars and nearest ATM CE/PE minute closes from TimescaleDB."""
    spot = load_spot_candles("NIFTY", trade_date, trade_date)
    if spot.empty:
        raise ValueError(f"No NIFTY spot candles found for {trade_date}")
    start = pd.Timestamp(f"{trade_date} {start_time}")
    end = pd.Timestamp(f"{trade_date} {end_time}")
    spot = spot[(spot.timestamp >= start) & (spot.timestamp <= end)].copy()
    if spot.empty:
        raise ValueError(f"No NIFTY spot candles between {start_time} and {end_time}")

    lo = float(spot.close.min()) - 500
    hi = float(spot.close.max()) + 500
    conn = get_connection()
    try:
        q = """
            SELECT (timestamp AT TIME ZONE 'Asia/Kolkata') AS timestamp,
                   symbol, strike, option_type, expiry, close
            FROM option_minute_candles
            WHERE timestamp >= %s::timestamptz AND timestamp <= %s::timestamptz
              AND option_type IN ('CE', 'PE', 'CALL', 'PUT')
              AND strike BETWEEN %s AND %s AND close > 0
            ORDER BY timestamp, expiry, strike
        """
        opt = pd.read_sql(q, conn, params=(f"{trade_date} {start_time}:00+05:30",
                                            f"{trade_date} {end_time}:59+05:30", lo, hi))
    finally:
        conn.close()
    if not opt.empty:
        opt["timestamp"] = pd.to_datetime(opt.timestamp).dt.floor("min")
        opt["strike"] = pd.to_numeric(opt.strike, errors="coerce")
        opt["close"] = pd.to_numeric(opt.close, errors="coerce")
        opt["right"] = opt.option_type.astype(str).str.upper().replace({"CALL": "CE", "PUT": "PE"})

    by_minute = {ts: grp for ts, grp in opt.groupby("timestamp")} if not opt.empty else {}
    packets: list[Dict[str, Any]] = []
    for row in spot.itertuples(index=False):
        ts = pd.Timestamp(row.timestamp).floor("min")
        stamp = ts.isoformat()
        spot_px = float(row.close)
        atm_strike = float(round(spot_px / 50.0) * 50.0)
        rows = []
        minute = by_minute.get(ts)
        if minute is not None:
            for right, side in (("CE", "CALL"), ("PE", "PUT")):
                candidates = minute[minute.right == right].copy()
                if candidates.empty:
                    continue
                candidates["dist"] = (candidates.strike - atm_strike).abs()
                candidates = candidates.sort_values(["dist", "expiry"]).drop_duplicates("strike")
                for selected in candidates.itertuples(index=False):
                    item = next((r for r in rows if r["strike"] == float(selected.strike)), None)
                    if item is None:
                        item = {"strike": float(selected.strike), "is_atm": False, "expiry": str(selected.expiry)}
                        rows.append(item)
                    item["is_atm"] = item["is_atm"] or float(selected.strike) == float(candidates.iloc[0].strike)
                    item.update({f"{side.lower()}_contract": str(selected.symbol),
                                 f"{side.lower()}_ltp": float(selected.close),
                                 f"{side.lower()}_source": "HISTORICAL_DB",
                                 f"{side.lower()}_quote_timestamp": stamp,
                                 f"{side.lower()}_delta": 0.5 if side == "CALL" else -0.5})
        packets.append({"type": "BAR", "timestamp": stamp, "spot": spot_px,
                        "forming_candle": {"timestamp": stamp, "open": float(row.open),
                                           "high": float(row.high), "low": float(row.low),
                                           "close": spot_px, "volume": float(row.volume or 0)},
                        "option_chain": {"underlying": "NIFTY", "atm_strike": atm_strike,
                                         "expiry": (str(rows[0].get("expiry")) if rows else None),
                                         "chain": rows}})
    warm = [{"timestamp": pd.Timestamp(r.timestamp).isoformat(), "open": float(r.open),
             "high": float(r.high), "low": float(r.low), "close": float(r.close),
             "volume": float(r.volume or 0)} for r in spot.itertuples(index=False)]
    return packets, warm


def pace_seconds(speed: float) -> float:
    """speed is simulated minutes per wall-clock second; 60 is one candle/second."""
    if speed <= 0:
        raise ValueError("Replay speed must be greater than zero")
    return 60.0 / speed
