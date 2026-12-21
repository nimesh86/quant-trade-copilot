"""Tick-level historical feed data for the isolated paper simulator."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Iterator, Tuple

import pandas as pd

from self_engine.data_loader import get_connection


SPOT_TICK_COLUMNS = [
    "timestamp", "exchange_ts", "symbol", "price", "volume", "ltq",
    "bid_price", "ask_price", "bid_qty", "ask_qty",
    "total_buy_qty", "total_sell_qty", "oi", "atp",
    "total_volume", "prev_oi", "turnover",
]
FUTURES_TICK_COLUMNS = SPOT_TICK_COLUMNS
MARKET_DEPTH_COLUMNS = [
    "timestamp", "exchange_ts", "symbol", "source_broker",
    "ltp", "total_buy_qty", "total_sell_qty", "bids", "asks",
]
OPTION_TICK_COLUMNS = [
    "timestamp", "symbol", "underlying", "expiry", "strike", "option_type",
    "relative_strike", "ltp", "volume", "oi", "oi_change", "iv", "bid_price",
    "ask_price", "delta", "gamma", "theta", "vega",
]


def _normalize_numeric(df: pd.DataFrame, cols: Tuple[str, ...]) -> pd.DataFrame:
    if df.empty:
        return df
    if "timestamp" in df.columns:
        df["timestamp"] = pd.to_datetime(df["timestamp"])
    if "exchange_ts" in df.columns:
        df["exchange_ts"] = pd.to_datetime(df["exchange_ts"], errors="coerce")
    for col in cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def fetch_futures_window(conn, start_ts: str, end_ts: str,
                         symbols: Tuple[str, ...] = ("NIFTY-I",)) -> pd.DataFrame:
    """Load raw futures ticks (separated from spot so futures basis never corrupts spot candles)."""
    query = """
        SELECT (timestamp AT TIME ZONE 'Asia/Kolkata') AS timestamp,
               (exchange_ts AT TIME ZONE 'Asia/Kolkata') AS exchange_ts,
               symbol, price, COALESCE(volume, 0) AS volume, ltq,
               bid_price, ask_price, bid_qty, ask_qty,
               total_buy_qty, total_sell_qty, oi, atp,
               total_volume, prev_oi, turnover
        FROM tick_data
        WHERE symbol = ANY(%s)
          AND timestamp >= %s::timestamptz AND timestamp <= %s::timestamptz
          AND price > 100
        ORDER BY timestamp
    """
    df = pd.read_sql(query, conn, params=(list(symbols), start_ts, end_ts))
    return _normalize_numeric(df, ("price", "ltq", "bid_price", "ask_price", "bid_qty", "ask_qty",
                                   "total_buy_qty", "total_sell_qty", "oi", "atp", "prev_oi", "turnover"))


def fetch_market_depth_window(conn, start_ts: str, end_ts: str,
                              symbols: Tuple[str, ...] | None = None) -> pd.DataFrame:
    """Load raw Best-5 bid/offer market depth snapshots from TimescaleDB `market_depth`."""
    if symbols:
        query = """
            SELECT (timestamp AT TIME ZONE 'Asia/Kolkata') AS timestamp,
                   (exchange_ts AT TIME ZONE 'Asia/Kolkata') AS exchange_ts,
                   symbol, source_broker, ltp, total_buy_qty, total_sell_qty, bids, asks
            FROM market_depth
            WHERE symbol = ANY(%s)
              AND timestamp >= %s::timestamptz AND timestamp <= %s::timestamptz
            ORDER BY timestamp
        """
        df = pd.read_sql(query, conn, params=(list(symbols), start_ts, end_ts))
    else:
        query = """
            SELECT (timestamp AT TIME ZONE 'Asia/Kolkata') AS timestamp,
                   (exchange_ts AT TIME ZONE 'Asia/Kolkata') AS exchange_ts,
                   symbol, source_broker, ltp, total_buy_qty, total_sell_qty, bids, asks
            FROM market_depth
            WHERE timestamp >= %s::timestamptz AND timestamp <= %s::timestamptz
            ORDER BY timestamp
        """
        df = pd.read_sql(query, conn, params=(start_ts, end_ts))
    return _normalize_numeric(df, ("ltp", "total_buy_qty", "total_sell_qty"))


def _fetch_tick_replay_window(conn, trade_date: str, start_ts: str, end_ts: str,
                              *, include_option_bars: bool = True,
                              include_option_snapshots: bool = True,
                              include_option_ticks: bool = True) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    spot_query = """
        SELECT (timestamp AT TIME ZONE 'Asia/Kolkata') AS timestamp,
               (exchange_ts AT TIME ZONE 'Asia/Kolkata') AS exchange_ts,
               symbol, price, COALESCE(volume, 0) AS volume, ltq,
               bid_price, ask_price, bid_qty, ask_qty,
               total_buy_qty, total_sell_qty, oi, atp,
               total_volume, prev_oi, turnover
        FROM tick_data
        WHERE symbol IN ('NIFTY', 'NIFTY 50')
          AND timestamp >= %s::timestamptz AND timestamp <= %s::timestamptz
          AND price > 100
        ORDER BY timestamp
    """
    spot = pd.read_sql(spot_query, conn, params=(start_ts, end_ts))

    if include_option_snapshots:
        option_query = """
            SELECT (timestamp AT TIME ZONE 'Asia/Kolkata') AS timestamp,
                   symbol, underlying, expiry, strike, option_type, relative_strike,
                   ltp, volume, oi, oi_change, iv, bid_price, ask_price,
                   delta, gamma, theta, vega
            FROM option_chain
            WHERE underlying = 'NIFTY'
              AND expiry >= %s::date
              AND timestamp >= %s::timestamptz AND timestamp <= %s::timestamptz
              AND option_type IN ('CE', 'PE') AND ltp > 0
            ORDER BY timestamp, expiry, strike, option_type
        """
        options = pd.read_sql(option_query, conn, params=(trade_date, start_ts, end_ts))
    else:
        options = pd.DataFrame(columns=OPTION_TICK_COLUMNS)

    if include_option_ticks:
        option_tick_query = """
            WITH known_contracts AS (
                SELECT DISTINCT upper(symbol) AS symbol
                FROM option_chain
                WHERE underlying = 'NIFTY' AND option_type IN ('CE', 'PE')
                  AND expiry >= %s::date
                  AND timestamp >= %s::timestamptz AND timestamp <= %s::timestamptz
            )
            SELECT (t.timestamp AT TIME ZONE 'Asia/Kolkata') AS timestamp,
                   (t.exchange_ts AT TIME ZONE 'Asia/Kolkata') AS exchange_ts,
                   t.symbol, t.price AS ltp, t.volume, t.ltq, t.oi, t.prev_oi,
                   t.atp, t.turnover,
                   t.bid_price, t.ask_price, t.bid_qty, t.ask_qty,
                   t.total_buy_qty, t.total_sell_qty,
                   q.expiry, q.strike, q.option_type, q.iv, q.delta,
                   q.gamma, q.theta, q.vega, q.oi_change
            FROM tick_data t
            JOIN known_contracts k ON upper(t.symbol) = k.symbol
            LEFT JOIN LATERAL (
                SELECT expiry, strike, option_type, iv, delta, gamma, theta, vega, oi_change
                FROM option_chain oc
                WHERE upper(oc.symbol) = k.symbol
                  AND oc.timestamp <= t.timestamp
                  AND oc.timestamp >= t.timestamp - INTERVAL '2 minutes'
                ORDER BY oc.timestamp DESC
                LIMIT 1
            ) q ON TRUE
            WHERE t.timestamp >= %s::timestamptz AND t.timestamp <= %s::timestamptz
              AND t.price > 0
            ORDER BY t.timestamp
        """
        option_ticks = pd.read_sql(option_tick_query, conn, params=(trade_date, start_ts, end_ts, start_ts, end_ts))
    else:
        option_ticks = pd.DataFrame(columns=["timestamp", "exchange_ts", "symbol", "ltp", "volume", "ltq", "oi", "prev_oi",
                                             "atp", "turnover", "bid_price", "ask_price", "bid_qty", "ask_qty",
                                             "total_buy_qty", "total_sell_qty",
                                             "expiry", "strike", "option_type", "iv", "delta", "gamma", "theta", "vega", "oi_change"])

    if include_option_bars:
        option_bar_query = """
            WITH contracts AS (
                SELECT DISTINCT ON (upper(symbol)) symbol, expiry, strike, option_type
                FROM option_chain
                WHERE underlying = 'NIFTY' AND option_type IN ('CE', 'PE')
                  AND expiry >= %s::date
                  AND timestamp >= %s::timestamptz AND timestamp <= %s::timestamptz
                ORDER BY upper(symbol), expiry, timestamp DESC
            )
            SELECT (b.timestamp AT TIME ZONE 'Asia/Kolkata') AS timestamp,
                   b.symbol, c.expiry, c.strike, c.option_type,
                   b.open, b.high, b.low, b.close, b.volume, b.oi
            FROM option_minute_candles b
            JOIN contracts c ON upper(b.symbol) = upper(c.symbol)
            WHERE b.timestamp >= %s::timestamptz AND b.timestamp <= %s::timestamptz
              AND NOT (COALESCE(b.volume, 0) = 1000 AND COALESCE(b.oi, 0) = 10000)
              AND b.close > 0
            ORDER BY b.timestamp, c.expiry, c.strike, c.option_type
        """
        option_bars = pd.read_sql(option_bar_query, conn, params=(trade_date, start_ts, end_ts, start_ts, end_ts))
    else:
        option_bars = pd.DataFrame(columns=["timestamp", "symbol", "expiry", "strike", "option_type",
                                            "open", "high", "low", "close", "volume", "oi"])

    _normalize_numeric(spot, ("price", "ltq", "bid_price", "ask_price", "bid_qty", "ask_qty",
                              "total_buy_qty", "total_sell_qty", "oi", "atp", "prev_oi", "turnover"))
    _normalize_numeric(options, ("ltp", "iv", "bid_price", "ask_price", "delta", "gamma", "theta", "vega"))
    _normalize_numeric(option_ticks, ("ltp", "ltq", "iv", "bid_price", "ask_price", "bid_qty", "ask_qty",
                                      "total_buy_qty", "total_sell_qty", "atp", "prev_oi", "turnover",
                                      "delta", "gamma", "theta", "vega"))
    _normalize_numeric(option_bars, ("open", "high", "low", "close"))
    return spot, options, option_ticks, option_bars


def count_tick_replay(trade_date: str, start_time: str = "09:15", end_time: str = "15:30",
                      *, include_depth: bool = False,
                      include_futures: bool = False,
                      include_option_ticks: bool = False) -> dict:
    """Fast metadata/row-count query so DBWS_INIT can be sent immediately before streaming chunks."""
    start = f"{trade_date} {start_time}:00+05:30"
    end = f"{trade_date} {end_time}:59.999999+05:30"
    conn = get_connection()
    futures_ticks = 0
    depth_rows = 0
    option_ticks = 0
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT COUNT(*) FROM tick_data
                WHERE symbol IN ('NIFTY', 'NIFTY 50')
                  AND timestamp >= %s::timestamptz AND timestamp <= %s::timestamptz
                  AND price > 100
            """, (start, end))
            spot_ticks = int(cur.fetchone()[0] or 0)
            if spot_ticks == 0:
                raise ValueError(f"No stored NIFTY spot ticks found for {trade_date} {start_time}–{end_time}")

            if include_futures:
                cur.execute("""
                    SELECT COUNT(*) FROM tick_data
                    WHERE symbol = 'NIFTY-I'
                      AND timestamp >= %s::timestamptz AND timestamp <= %s::timestamptz
                      AND price > 100
                """, (start, end))
                futures_ticks = int(cur.fetchone()[0] or 0)

            if include_depth:
                cur.execute("""
                    SELECT COUNT(*) FROM market_depth
                    WHERE timestamp >= %s::timestamptz AND timestamp <= %s::timestamptz
                """, (start, end))
                depth_rows = int(cur.fetchone()[0] or 0)

            if include_option_ticks:
                cur.execute("""
                    WITH known_contracts AS (
                        SELECT DISTINCT upper(symbol) AS symbol
                        FROM option_chain
                        WHERE underlying = 'NIFTY' AND option_type IN ('CE', 'PE')
                          AND expiry >= %s::date
                          AND timestamp >= %s::timestamptz AND timestamp <= %s::timestamptz
                    )
                    SELECT COUNT(*)
                    FROM tick_data t
                    JOIN known_contracts k ON upper(t.symbol) = k.symbol
                    WHERE t.timestamp >= %s::timestamptz AND t.timestamp <= %s::timestamptz
                      AND t.price > 0
                """, (trade_date, start, end, start, end))
                option_ticks = int(cur.fetchone()[0] or 0)

            cur.execute("""
                WITH contracts AS (
                    SELECT DISTINCT upper(symbol) AS symbol
                    FROM option_chain
                    WHERE underlying = 'NIFTY' AND option_type IN ('CE', 'PE')
                      AND expiry >= %s::date
                      AND timestamp >= %s::timestamptz AND timestamp <= %s::timestamptz
                )
                SELECT COUNT(*), COUNT(DISTINCT b.timestamp)
                FROM option_minute_candles b
                JOIN contracts c ON upper(b.symbol) = c.symbol
                WHERE b.timestamp >= %s::timestamptz AND b.timestamp <= %s::timestamptz
                  AND NOT (COALESCE(b.volume, 0) = 1000 AND COALESCE(b.oi, 0) = 10000)
                  AND b.close > 0
            """, (trade_date, start, end, start, end))
            ob_row = cur.fetchone()
            option_bars = int(ob_row[0] or 0)
            option_bar_minutes = int(ob_row[1] or 0)

            option_snapshots = 0
            option_quote_rows = 0
            if option_bar_minutes == 0:
                cur.execute("""
                    SELECT COUNT(*), COUNT(DISTINCT timestamp)
                    FROM option_chain
                    WHERE underlying = 'NIFTY'
                      AND expiry >= %s::date
                      AND timestamp >= %s::timestamptz AND timestamp <= %s::timestamptz
                      AND option_type IN ('CE', 'PE') AND ltp > 0
                """, (trade_date, start, end))
                oc_row = cur.fetchone()
                option_quote_rows = int(oc_row[0] or 0)
                option_snapshots = int(oc_row[1] or 0)
    finally:
        conn.close()

    total = spot_ticks + futures_ticks + depth_rows + option_ticks + option_snapshots + option_bar_minutes
    return {
        "spot_ticks": spot_ticks,
        "futures_ticks": futures_ticks,
        "depth_rows": depth_rows,
        "option_snapshots": option_snapshots,
        "option_quote_rows": option_quote_rows,
        "option_ticks": option_ticks,
        "option_bars": option_bars,
        "option_bar_minutes": option_bar_minutes,
        "total": total,
    }


def iter_tick_replay_chunks(trade_date: str, start_time: str = "09:15", end_time: str = "15:30",
                            *, chunk_minutes: int = 15,
                            has_option_bars: bool = False) -> Iterator[Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]]:
    """Yield (spot, options, option_ticks, option_bars) in chronological time chunks."""
    start_dt = datetime.strptime(f"{trade_date} {start_time}:00", "%Y-%m-%d %H:%M:%S")
    end_dt = datetime.strptime(f"{trade_date} {end_time}:59", "%Y-%m-%d %H:%M:%S")
    cur_dt = start_dt
    step = timedelta(minutes=max(1, int(chunk_minutes)))
    conn = get_connection()
    try:
        while cur_dt <= end_dt:
            next_dt = min(end_dt + timedelta(seconds=1), cur_dt + step)
            c_start = f"{cur_dt.strftime('%Y-%m-%d %H:%M:%S')}+05:30"
            if next_dt > end_dt:
                c_end = f"{trade_date} {end_time}:59.999999+05:30"
            else:
                c_end = f"{(next_dt - timedelta(microseconds=1)).strftime('%Y-%m-%d %H:%M:%S.%f')}+05:30"
            yield _fetch_tick_replay_window(
                conn, trade_date, c_start, c_end,
                include_option_bars=has_option_bars,
                include_option_snapshots=not has_option_bars,
                include_option_ticks=False,
            )
            cur_dt = next_dt
    finally:
        conn.close()


def iter_live_replay_chunks(
    trade_date: str,
    start_time: str = "09:15",
    end_time: str = "15:30",
    *,
    chunk_minutes: int = 15,
    has_option_bars: bool = False,
    include_futures: bool = True,
    include_depth: bool = True,
    include_option_ticks: bool = True,
    depth_symbols: Tuple[str, ...] | None = None,
) -> Iterator[Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]]:
    """Yield (spot, futures, options, option_ticks, option_bars, depth) in chronological chunks."""
    start_dt = datetime.strptime(f"{trade_date} {start_time}:00", "%Y-%m-%d %H:%M:%S")
    end_dt = datetime.strptime(f"{trade_date} {end_time}:59", "%Y-%m-%d %H:%M:%S")
    cur_dt = start_dt
    step = timedelta(minutes=max(1, int(chunk_minutes)))
    conn = get_connection()
    try:
        while cur_dt <= end_dt:
            next_dt = min(end_dt + timedelta(seconds=1), cur_dt + step)
            c_start = f"{cur_dt.strftime('%Y-%m-%d %H:%M:%S')}+05:30"
            if next_dt > end_dt:
                c_end = f"{trade_date} {end_time}:59.999999+05:30"
            else:
                c_end = f"{(next_dt - timedelta(microseconds=1)).strftime('%Y-%m-%d %H:%M:%S.%f')}+05:30"
            spot, options, option_ticks, option_bars = _fetch_tick_replay_window(
                conn, trade_date, c_start, c_end,
                include_option_bars=has_option_bars,
                include_option_snapshots=not has_option_bars,
                include_option_ticks=include_option_ticks,
            )
            futures = fetch_futures_window(conn, c_start, c_end) if include_futures else pd.DataFrame(columns=FUTURES_TICK_COLUMNS)
            depth = fetch_market_depth_window(conn, c_start, c_end, symbols=depth_symbols) if include_depth else pd.DataFrame(columns=MARKET_DEPTH_COLUMNS)
            yield spot, futures, options, option_ticks, option_bars, depth
            cur_dt = next_dt
    finally:
        conn.close()


def load_tick_replay(trade_date: str, start_time: str = "09:15", end_time: str = "15:30") -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Load raw NIFTY spot ticks and recorded option quote/Greek snapshots.

    Spot and any persisted contract ticks are replayed from ``tick_data``.
    Option-chain snapshots provide ATM quotes/Greeks for historical periods
    where the VPS did not persist raw option ticks.
    """
    start = f"{trade_date} {start_time}:00+05:30"
    end = f"{trade_date} {end_time}:59.999999+05:30"
    conn = get_connection()
    try:
        spot, options, option_ticks, option_bars = _fetch_tick_replay_window(conn, trade_date, start, end)
    finally:
        conn.close()
    if spot.empty:
        raise ValueError(f"No stored NIFTY spot ticks found for {trade_date} {start_time}–{end_time}")
    return spot, options, option_ticks, option_bars


def pace_seconds(speed: float) -> float:
    """Convert replay speed in simulated minutes per wall-clock second."""
    if speed <= 0:
        raise ValueError("Replay speed must be greater than zero")
    return 60.0 / speed
