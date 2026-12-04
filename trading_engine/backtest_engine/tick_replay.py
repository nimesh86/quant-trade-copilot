"""
Real Option-Tick & Option-Chain Replay Helper for AITraderBacktestEngine.

When recompute_signals=True, replays entries/exits against stored TimescaleDB
`tick_data` / `option_chain` Bid/Ask ticks whenever available for the trade date,
and applies realistic market-order execution slippage (`+0.50`/side NIFTY, `+1.50`/side SENSEX).
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Any, Dict, Optional, Tuple


class OptionTickReplayer:
    """Connects to TimescaleDB (if available) to replay real option ticks for backtest trades."""

    def __init__(self) -> None:
        self._conn = None
        self._available_dates: set[str] = set()
        self._init_attempted = False

    def _ensure_conn(self) -> bool:
        if self._init_attempted:
            return self._conn is not None
        self._init_attempted = True
        try:
            import psycopg2
            from dotenv import load_dotenv

            load_dotenv("/opt/quant-trade-copilot/.env")
            load_dotenv()
            dsn = os.getenv("TIMESCALE_URL") or os.getenv("DATABASE_URL")
            if not dsn:
                return False
            self._conn = psycopg2.connect(dsn, connect_timeout=2)
            cur = self._conn.cursor()
            cur.execute("SELECT DISTINCT timestamp::date FROM option_chain WHERE timestamp >= NOW() - INTERVAL '45 days'")
            self._available_dates = {str(r[0]) for r in cur.fetchall()}
            return True
        except Exception:
            self._conn = None
            return False

    def has_ticks_for_date(self, date_str: str) -> bool:
        if not self._ensure_conn():
            return False
        return str(date_str)[:10] in self._available_dates

    @staticmethod
    def market_slippage_per_side(symbol: str) -> float:
        from trading_engine.core.trading_rules import get_market_slippage_per_side
        return get_market_slippage_per_side(symbol, execution_mode="BACKTEST")

    @staticmethod
    def _advance_paper_trailing_sl(
        entry_px: float,
        opt_ltp: float,
        sl_px: float,
        peak_price: float,
        trailing_stage: int,
        trailed: bool,
        trail_trig_pts: float = 11.0,
        trail_lock_pts: float = 4.0,
        vol_pts: float = 0.0,
        tgt_pts: Optional[float] = None,
    ) -> Tuple[float, float, int, bool]:
        """Delegate to UnifiedAITraderStrategy.advance_option_trailing_sl SSOT."""
        from trading_engine.quant_core.strategies.unified_ai_trader import UnifiedAITraderStrategy
        return UnifiedAITraderStrategy.advance_option_trailing_sl(
            entry_px=entry_px,
            opt_ltp=opt_ltp,
            sl_px=sl_px,
            peak_price=peak_price,
            trailing_stage=trailing_stage,
            trailed=trailed,
            trail_trig_pts=trail_trig_pts,
            trail_lock_pts=trail_lock_pts,
            vol_pts=vol_pts,
            tgt_pts=tgt_pts,
        )

    def replay_trade_on_ticks(
        self,
        symbol: str,
        contract: str,
        strike: float,
        opt_type: str,
        entry_dt_str: str,
        sl_pts: float,
        tgt_pts: float,
        trail_trig_pts: float,
        trail_lock_pts: float,
        timeout_minutes: Optional[int] = 15,
    ) -> Optional[Dict[str, Any]]:
        """
        Replays a single trade against real stored `tick_data` / `option_chain` Bid/Ask ticks.
        Returns dict with entry_price, exit_price, exit_time, exit_reason, or None if ticks unavailable.
        """
        if not strike or strike <= 0:
            return None

        sym = "SENSEX" if "SENSEX" in str(symbol).upper() or "SENSEX" in str(contract).upper() else "NIFTY"
        d_str = entry_dt_str[:10]
        slip = self.market_slippage_per_side(sym)
        if not self._ensure_conn() or self._conn is None or d_str not in self._available_dates:
            return self._replay_on_option_candles(
                sym, contract, strike, opt_type, entry_dt_str,
                sl_pts, tgt_pts, trail_trig_pts, trail_lock_pts, timeout_minutes, slip
            )
        try:
            cur = self._conn.cursor()
            cur.execute(
                """
                SELECT symbol, price, ask_price FROM tick_data
                WHERE symbol LIKE %s AND symbol LIKE %s AND symbol LIKE %s
                  AND timestamp >= %s::timestamp AND timestamp <= (%s::timestamp + INTERVAL '2 minutes')
                ORDER BY timestamp ASC LIMIT 1
                """,
                (f"{sym}%", f"% {int(float(strike))} %", f"%{opt_type}", entry_dt_str, entry_dt_str),
            )
            en_row = cur.fetchone()
            if not en_row:
                cur.execute(
                    """
                    SELECT symbol, ltp, ask_price FROM option_chain
                    WHERE underlying=%s AND strike=%s AND option_type=%s
                      AND timestamp >= %s::timestamp AND timestamp <= (%s::timestamp + INTERVAL '2 minutes')
                    ORDER BY timestamp ASC LIMIT 1
                    """,
                    (sym, float(strike), opt_type, entry_dt_str, entry_dt_str),
                )
                en_row = cur.fetchone()
            if not en_row:
                return self._replay_on_option_candles(
                    sym, contract, strike, opt_type, entry_dt_str,
                    sl_pts, tgt_pts, trail_trig_pts, trail_lock_pts, timeout_minutes, slip
                )

            tick_sym, en_ltp, en_ask = en_row
            entry_px = round(float(en_ask or en_ltp or 0.0) + slip, 2)
            if entry_px <= 0:
                return None

            en_dt = datetime.strptime(entry_dt_str[:19], "%Y-%m-%d %H:%M:%S")
            eod_dt = datetime.strptime(f"{d_str} 15:15:00", "%Y-%m-%d %H:%M:%S")
            end_dt = min(eod_dt, en_dt + timedelta(minutes=timeout_minutes)) if timeout_minutes else eod_dt

            cur.execute(
                """
                SELECT timestamp, price, bid_price FROM tick_data
                WHERE symbol=%s AND timestamp > %s::timestamp AND timestamp <= %s::timestamp
                ORDER BY timestamp ASC
                """,
                (tick_sym, en_dt, end_dt),
            )
            ticks = cur.fetchall()
            if not ticks:
                cur.execute(
                    """
                    SELECT timestamp, ltp, bid_price FROM option_chain
                    WHERE symbol=%s AND timestamp > %s::timestamp AND timestamp <= %s::timestamp
                    ORDER BY timestamp ASC
                    """,
                    (tick_sym, en_dt, end_dt),
                )
                ticks = cur.fetchall()
            if not ticks:
                return self._replay_on_option_candles(
                    sym, contract, strike, opt_type, entry_dt_str,
                    sl_pts, tgt_pts, trail_trig_pts, trail_lock_pts, timeout_minutes, slip
                )

            sl_px = max(5.0, entry_px - sl_pts)
            tgt_px = entry_px + tgt_pts
            peak_price = entry_px
            trailing_stage = 0
            trailed = False
            exit_ts = ticks[-1][0]
            ex_naive = exit_ts.replace(tzinfo=None) if getattr(exit_ts, "tzinfo", None) else exit_ts
            exit_px = float(ticks[-1][2] or ticks[-1][1] or entry_px)
            exit_reason = "EOD Square-off" if ex_naive >= eod_dt else (
                f"{timeout_minutes}-Min Timeout Exit" if timeout_minutes else "EOD Square-off"
            )

            from trading_engine.quant_core.strategies.unified_ai_trader import UnifiedAITraderStrategy
            vol_state: Dict[str, Any] = {}
            for ts_tick, t_px, t_bid in ticks:
                px = float(t_bid or t_px or 0.0)
                if px <= 0:
                    continue
                ts_naive_t = ts_tick.replace(tzinfo=None) if getattr(ts_tick, "tzinfo", None) else ts_tick
                vol_pts = UnifiedAITraderStrategy.update_option_candle_volatility(vol_state, px, now=ts_naive_t)
                sl_px, peak_price, trailing_stage, trailed = self._advance_paper_trailing_sl(
                    entry_px=entry_px,
                    opt_ltp=px,
                    sl_px=sl_px,
                    peak_price=peak_price,
                    trailing_stage=trailing_stage,
                    trailed=trailed,
                    trail_trig_pts=trail_trig_pts,
                    trail_lock_pts=trail_lock_pts,
                    vol_pts=vol_pts,
                    tgt_pts=tgt_pts,
                )
                if px <= sl_px:
                    exit_px = sl_px
                    exit_ts = ts_tick
                    exit_reason = "Trailing SL Hit (Real Tick)" if trailed else "Stop Loss Hit (Real Tick)"
                    break
                if px >= tgt_px:
                    exit_px = tgt_px
                    exit_ts = ts_tick
                    exit_reason = "Target Hit (Real Tick)"
                    break

            exit_px = round(max(0.05, exit_px - slip), 2)
            ex_naive = exit_ts.replace(tzinfo=None) if hasattr(exit_ts, "tzinfo") and exit_ts.tzinfo else exit_ts
            return {
                "entry_price": entry_px,
                "exit_price": exit_px,
                "exit_time": ex_naive.strftime("%Y-%m-%d %H:%M:%S") if hasattr(ex_naive, "strftime") else str(ex_naive)[:19],
                "exit_reason": exit_reason,
                "sl_price": round(sl_px, 2),
                "target_price": round(tgt_px, 2),
                "tick_symbol": tick_sym,
            }
        except Exception:
            try:
                self._conn.rollback()
            except Exception:
                pass
            return None

    def _replay_on_option_candles(
        self,
        sym: str,
        contract: str,
        strike: float,
        opt_type: str,
        entry_dt_str: str,
        sl_pts: float,
        tgt_pts: float,
        trail_trig_pts: float,
        trail_lock_pts: float,
        timeout_minutes: Optional[int],
        slip: float,
    ) -> Optional[Dict[str, Any]]:
        """
        Fallback when tick_data/option_chain has no ticks for that date:
        1. Load 1-min option candles from TimescaleDB `option_minute_candles`.
        2. If not cached yet, fetch real historical candles via Breeze (`fetch_contract_candles`)
           and store them in `option_minute_candles` for future backtests.
        """
        d_str = entry_dt_str[:10]
        candles: List[Dict[str, Any]] = []
        try:
            if self._conn is not None and contract:
                cur = self._conn.cursor()
                for tbl in ("option_minute_candles", "minute_candles"):
                    cur.execute(
                        f"""
                        SELECT timestamp, open, high, low, close
                        FROM {tbl}
                        WHERE symbol = %s
                          AND timestamp >= %s::timestamptz
                          AND timestamp < (%s::date + INTERVAL '1 day')::timestamptz
                        ORDER BY timestamp ASC
                        """,
                        (contract, f"{d_str} 00:00:00+05:30", d_str),
                    )
                    rows = cur.fetchall()
                    if rows:
                        for ts_c, o_px, h_px, l_px, c_px in rows:
                            ts_naive = ts_c.replace(tzinfo=None) if getattr(ts_c, "tzinfo", None) else ts_c
                            candles.append({
                                "dt": ts_naive,
                                "open": float(o_px), "high": float(h_px),
                                "low": float(l_px), "close": float(c_px),
                            })
                        break
        except Exception:
            try:
                self._conn.rollback()
            except Exception:
                pass

        if not candles and contract:
            try:
                from trading_engine.web.contract_data_manager import fetch_contract_candles
                res = fetch_contract_candles(contract, target_date=d_str, db_engine=None)
                raw = res.get("candles") or []
                for c in raw:
                    t_str = str(c.get("time") or "")
                    if len(t_str) == 16:
                        t_str = f"{t_str}:00"
                    if not t_str.startswith(d_str):
                        continue
                    dt_c = datetime.strptime(t_str[:19], "%Y-%m-%d %H:%M:%S")
                    candles.append({
                        "dt": dt_c,
                        "open": float(c["open"]), "high": float(c["high"]),
                        "low": float(c["low"]), "close": float(c["close"]),
                    })
                if candles and self._conn is not None:
                    self._store_option_candles(contract, float(strike), opt_type, d_str, candles, raw)
            except Exception:
                pass

        if not candles:
            return None

        en_dt = datetime.strptime(entry_dt_str[:19], "%Y-%m-%d %H:%M:%S")
        eod_dt = datetime.strptime(f"{d_str} 15:15:00", "%Y-%m-%d %H:%M:%S")
        end_dt = min(eod_dt, en_dt + timedelta(minutes=timeout_minutes)) if timeout_minutes else eod_dt

        entry_bar = min(candles, key=lambda b: abs((b["dt"] - en_dt).total_seconds()))
        if abs((entry_bar["dt"] - en_dt).total_seconds()) > 180:
            return None

        entry_px = round(float(entry_bar["open"]) + slip, 2)
        if entry_px <= 0:
            return None

        sl_px = max(5.0, entry_px - sl_pts)
        tgt_px = entry_px + tgt_pts
        peak_price = entry_px
        trailing_stage = 0
        trailed = False

        fwd = [b for b in candles if b["dt"] >= entry_bar["dt"] and b["dt"] <= end_dt]
        if not fwd:
            return None

        exit_ts = fwd[-1]["dt"]
        exit_px = float(fwd[-1]["close"])
        exit_reason = "EOD Square-off" if exit_ts >= eod_dt else (
            f"{timeout_minutes}-Min Timeout Exit" if timeout_minutes else "EOD Square-off"
        )

        from trading_engine.core.sync_switches import load_sync_switches
        from trading_engine.quant_core.strategies.unified_ai_trader import UnifiedAITraderStrategy
        trail_first = bool(load_sync_switches().get("e03_candle_replay_trail_first", True))
        vol_state: Dict[str, Any] = {}

        for b in fwd:
            hi = float(b["high"])
            lo = float(b["low"])
            vol_pts = UnifiedAITraderStrategy.update_option_candle_volatility(
                vol_state, hi, candle_hl=max(0.0, hi - lo)
            )
            if trail_first:
                sl_px, peak_price, trailing_stage, trailed = self._advance_paper_trailing_sl(
                    entry_px=entry_px,
                    opt_ltp=hi,
                    sl_px=sl_px,
                    peak_price=peak_price,
                    trailing_stage=trailing_stage,
                    trailed=trailed,
                    trail_trig_pts=trail_trig_pts,
                    trail_lock_pts=trail_lock_pts,
                    vol_pts=vol_pts,
                    tgt_pts=tgt_pts,
                )
            if lo <= sl_px:
                exit_px = sl_px
                exit_ts = b["dt"]
                exit_reason = "Trailing SL Hit (Real Candle)" if trailed else "Stop Loss Hit (Real Candle)"
                break
            if hi >= tgt_px:
                exit_px = tgt_px
                exit_ts = b["dt"]
                exit_reason = "Target Hit (Real Candle)"
                break
            if not trail_first:
                sl_px, peak_price, trailing_stage, trailed = self._advance_paper_trailing_sl(
                    entry_px=entry_px,
                    opt_ltp=hi,
                    sl_px=sl_px,
                    peak_price=peak_price,
                    trailing_stage=trailing_stage,
                    trailed=trailed,
                    trail_trig_pts=trail_trig_pts,
                    trail_lock_pts=trail_lock_pts,
                    vol_pts=vol_pts,
                    tgt_pts=tgt_pts,
                )

        if exit_ts <= en_dt:
            exit_ts = en_dt + timedelta(seconds=45)
        exit_px = round(max(0.05, exit_px - slip), 2)
        return {
            "entry_price": entry_px,
            "exit_price": exit_px,
            "exit_time": exit_ts.strftime("%Y-%m-%d %H:%M:%S"),
            "exit_reason": exit_reason,
            "sl_price": round(sl_px, 2),
            "target_price": round(tgt_px, 2),
            "tick_symbol": contract,
        }

    def _store_option_candles(
        self,
        contract: str,
        strike: float,
        opt_type: str,
        d_str: str,
        candles: List[Dict[str, Any]],
        raw: List[Dict[str, Any]],
    ) -> None:
        """Persist fetched 1-min option candles into TimescaleDB `option_minute_candles`."""
        try:
            exp_dt = datetime.strptime(d_str, "%Y-%m-%d").date()
            cur = self._conn.cursor()
            rows = []
            for b, r in zip(candles, raw):
                rows.append((
                    f"{b['dt'].strftime('%Y-%m-%d %H:%M:%S')}+05:30",
                    contract, strike, opt_type, exp_dt,
                    b["open"], b["high"], b["low"], b["close"],
                    int(r.get("volume", 0) or 0),
                ))
            cur.executemany(
                """
                INSERT INTO option_minute_candles
                    (timestamp, symbol, strike, option_type, expiry, open, high, low, close, volume)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                rows,
            )
            self._conn.commit()
        except Exception:
            try:
                self._conn.rollback()
            except Exception:
                pass

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
