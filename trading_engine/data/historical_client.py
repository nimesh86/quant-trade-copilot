"""
Historical Data API Client for Quant Engine.
────────────────────────────────────────────
Implements the 'Historical Data API Source' integration for Backtest and Quant Core.
Connects to remote VPS (e.g. https://kesarisoft.com) to retrieve 1-minute historical
candles for spot indices and option contracts, with local disk caching for instant replay.
"""
import os
import json
import logging
import urllib.request
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, List, Dict, Any, Union
import pandas as pd

from trading_engine.core.app_config import app_config_manager

logger = logging.getLogger("HistoricalDataClient")


class DataIntegrityError(RuntimeError):
    """Raised when spot/contract candle data fails integrity checks (e.g. duplicate timestamps or mixed symbols)."""

CACHE_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "cache"
DEFAULT_LOCAL_CSV = Path(__file__).resolve().parent.parent / "ai" / "kronos_src" / "finetune_csv" / "data" / "nifty_1min.csv"


class HistoricalDataClient:
    """
    Client for fetching historical candle data based on active Engine Configuration.
    Supports:
      - 'vps' / 'cloud': Queries remote VPS API (e.g. https://kesarisoft.com/api/candles)
      - 'local': Uses local CSV / DuckDB storage
      - 'broker': Broker direct historical API
    """

    def __init__(self, base_url: Optional[str] = None):
        self.base_url = (base_url or "https://kesarisoft.com").rstrip("/")
        self.cache_dir = CACHE_DIR
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.network_calls = 0
        self.cache_hits = 0
        self._missing_file = self.cache_dir / "_missing_cache.json"
        self._missing_cache = set()
        if self._missing_file.exists():
            try:
                self._missing_cache = set(json.loads(self._missing_file.read_text(encoding="utf-8")))
            except Exception:
                pass

    def fetch_candles_for_date_range(
        self,
        symbol: str = "NIFTY",
        start_date: Optional[str] = None,
        end_date: Optional[str] = None
    ) -> pd.DataFrame:
        """
        Fetches 1-minute candles between start_date and end_date (inclusive).
        Checks the active configuration in AppConfigManager:
          - If 'vps' (or endpoint points to VPS): queries the remote API day-by-day with caching.
          - If 'local': reads local CSV/DuckDB.
        """
        hist_source, hist_endpoint = app_config_manager.get_hist_source()
        active_endpoint = (hist_endpoint or self.base_url).rstrip("/")

        logger.info(f"[HistoricalDataClient] Fetching {symbol} from {start_date} to {end_date} via '{hist_source}' ({active_endpoint})")

        # If source is set to local, load local file directly
        if hist_source == "local":
            return self._load_local_data(symbol, start_date, end_date)

        # Fast path for historical NIFTY periods prior to late-October 2026:
        # The local embedded dataset is authoritative; avoids 120+ sequential HTTP roundtrips to VPS
        if symbol.upper() in ("NIFTY", "NIFTY50", "NIFTY 50") and start_date and start_date < "2026-10-20" and DEFAULT_LOCAL_CSV.exists():
            local_df = self._load_local_data(symbol, start_date, min(end_date or "2026-10-26", "2026-10-20"))
            if not local_df.empty:
                if not end_date or end_date <= "2026-10-20":
                    return local_df
                # If requested range extends past 2026-10-20, fetch remainder from VPS
                try:
                    remainder_df = self._fetch_from_vps_api(active_endpoint, symbol, "2026-10-21", end_date)
                    if not remainder_df.empty:
                        return pd.concat([local_df, remainder_df], ignore_index=True)
                except DataIntegrityError:
                    raise
                except Exception as e:
                    logger.warning(f"[HistoricalDataClient] Remainder VPS fetch failed ({e}); returning local data truncated at 2026-10-20.")
                return local_df

        # VPS / Remote API Source
        try:
            return self._fetch_from_vps_api(active_endpoint, symbol, start_date, end_date)
        except DataIntegrityError:
            raise
        except Exception as e:
            logger.warning(f"[HistoricalDataClient] VPS fetch failed ({e}). Falling back to local data source.")
            return self._load_local_data(symbol, start_date, end_date)

    def _fetch_from_vps_api(
        self,
        endpoint: str,
        symbol: str,
        start_date: Optional[str],
        end_date: Optional[str]
    ) -> pd.DataFrame:
        """
        Queries VPS historical API day-by-day across the requested calendar range.
        Caches individual daily candle responses locally in data/cache/.
        """
        # Default to last 30 days if dates not provided
        if not start_date:
            start_date = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
        if not end_date:
            end_date = datetime.now().strftime("%Y-%m-%d")

        try:
            s_dt = datetime.strptime(start_date[:10], "%Y-%m-%d")
            e_dt = datetime.strptime(end_date[:10], "%Y-%m-%d")
        except Exception:
            s_dt = datetime.now() - timedelta(days=7)
            e_dt = datetime.now()

        # Normalize symbol name
        clean_sym = symbol.upper().replace(" 50", "").strip()
        is_spot_index = clean_sym in ["NIFTY", "BANKNIFTY", "SENSEX", "FINNIFTY"]

        all_candles: List[Dict[str, Any]] = []
        cur = s_dt

        while cur <= e_dt:
            # Skip Saturday (5) and Sunday (6)
            if cur.weekday() < 5:
                date_str = cur.strftime("%Y-%m-%d")
                day_candles = self._fetch_or_cache_day(endpoint, clean_sym, date_str, is_spot_index)
                if day_candles:
                    all_candles.extend(day_candles)
            cur += timedelta(days=1)

        if not all_candles:
            logger.warning(f"[HistoricalDataClient] 0 candles returned from VPS for {clean_sym} [{start_date} to {end_date}]. Falling back to local data source.")
            return self._load_local_data(clean_sym, start_date, end_date)

        df = pd.DataFrame(all_candles)

        # Normalize timestamp column (prioritize exchange session 'time' string e.g. '2026-10-29 09:15')
        if "time" in df.columns:
            df["timestamp"] = pd.to_datetime(df["time"])
        elif "timestamp" in df.columns:
            if isinstance(df["timestamp"].iloc[0], (int, float)):
                df["timestamp"] = pd.to_datetime(df["timestamp"], unit="s")
            else:
                df["timestamp"] = pd.to_datetime(df["timestamp"])

        # Ensure required numeric columns exist
        for col in ["open", "high", "low", "close", "volume"]:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)

        if df["timestamp"].duplicated().any():
            dup_count = int(df["timestamp"].duplicated().sum())
            if is_spot_index:
                raise DataIntegrityError(f"[HistoricalDataClient] Duplicate timestamps ({dup_count}) detected in spot feed for {clean_sym}")
            logger.warning(f"[HistoricalDataClient] Dropping {dup_count} duplicate timestamps for {clean_sym}")
            df = df.sort_values("timestamp").drop_duplicates(subset=["timestamp"]).reset_index(drop=True)
        else:
            df = df.sort_values("timestamp").reset_index(drop=True)
        logger.info(f"[HistoricalDataClient] Successfully loaded {len(df)} candles from VPS API (cache hits: {self.cache_hits}, network: {self.network_calls})")
        return df

    def _fetch_from_db(self, symbol: str, date_str: str) -> List[Dict[str, Any]]:
        """Directly queries TimescaleDB minute_candles table if database is locally available."""
        try:
            db_url = os.environ.get("DB_URL") or "postgresql://postgres:postgres@localhost:5432/trading"
            import psycopg2
            with psycopg2.connect(db_url, connect_timeout=1) as conn:
                with conn.cursor() as cur:
                    sym_candidates = [symbol]
                    if symbol == "NIFTY":
                        # Spot index only; never mix NIFTY-I futures into spot feed
                        sym_candidates = ["NIFTY", "NIFTY 50"]
                    
                    rows = []
                    matched_symbol = symbol
                    for s_cand in sym_candidates:
                        cur.execute("""
                            SELECT timestamp, open, high, low, close, volume 
                            FROM minute_candles 
                            WHERE symbol = %s 
                              AND timestamp >= %s AND timestamp <= %s
                              AND close > 0
                            ORDER BY timestamp ASC;
                        """, (s_cand, f"{date_str} 00:00:00+05:30", f"{date_str} 23:59:59+05:30"))
                        res = cur.fetchall()
                        if res and len(res) >= 30:
                            rows = res
                            matched_symbol = s_cand
                            break

                    # If minute_candles not populated yet (e.g. current trading day before EOD rollup), fallback to real-time tick_data
                    if not rows:
                        for s_cand in sym_candidates:
                            cur.execute("""
                                SELECT time_bucket('1 minute', timestamp) AS bucket,
                                       first(price, timestamp) as o,
                                       max(price) as h,
                                       min(price) as l,
                                       last(price, timestamp) as c,
                                       coalesce(max(volume), 0) as v
                                FROM tick_data
                                WHERE timestamp >= %s AND timestamp <= %s
                                  AND symbol = %s
                                GROUP BY bucket ORDER BY bucket ASC;
                            """, (f"{date_str} 00:00:00+05:30", f"{date_str} 23:59:59+05:30", s_cand))
                            res = cur.fetchall()
                            if res and len(res) >= 10:
                                rows = res
                                matched_symbol = s_cand
                                break

                    if rows:
                        candles = [
                            {
                                "symbol": matched_symbol,
                                "time": r[0].strftime("%Y-%m-%d %H:%M") if hasattr(r[0], "strftime") else str(r[0])[:16],
                                "timestamp": r[0].timestamp() if hasattr(r[0], "timestamp") else 0,
                                "open": float(r[1]),
                                "high": float(r[2]),
                                "low": float(r[3]),
                                "close": float(r[4]),
                                "volume": int(r[5] or 0),
                            }
                            for r in rows
                        ]
                        from trading_engine.core.trading_rules import normalize_cumulative_bar_volumes
                        candles, _ = normalize_cumulative_bar_volumes(candles)
                        return candles
        except Exception:
            pass
        return []

    def _fetch_or_cache_day(
        self,
        endpoint: str,
        symbol: str,
        date_str: str,
        is_spot_index: bool
    ) -> List[Dict[str, Any]]:
        """
        Returns candle list for a single trading date, reading from disk cache if available.
        """
        cache_file = self.cache_dir / f"candles_{symbol}_{date_str}.json"

        # Check local cache
        today_iso = datetime.now().strftime("%Y-%m-%d")
        if cache_file.exists():
            try:
                data = json.loads(cache_file.read_text(encoding="utf-8"))
                # If cached file is for today but has fewer than 365 bars (partial day cached earlier during trading), bypass stale cache
                is_stale_today = (date_str == today_iso and isinstance(data, list) and len(data) < 365)
                has_dups = False
                if is_spot_index and isinstance(data, list) and len(data) > 1:
                    times = [c.get("time") or c.get("timestamp") for c in data]
                    has_dups = len(times) != len(set(times))
                if isinstance(data, list) and len(data) > 0 and not is_stale_today and not has_dups:
                    self.cache_hits += 1
                    return data
            except Exception:
                pass

        # Check direct local database if available (avoids loopback network roundtrips)
        db_candles = self._fetch_from_db(symbol, date_str)
        if db_candles:
            try:
                cache_file.write_text(json.dumps(db_candles), encoding="utf-8")
            except Exception:
                pass
            return db_candles

        # Local missing set check
        cache_key = f"{symbol}_{date_str}"
        if cache_key in self._missing_cache:
            return []

        # Network query
        self.network_calls += 1
        if is_spot_index and symbol == "NIFTY":
            url = f"{endpoint}/api/candles?date={date_str}"
        else:
            url = f"{endpoint}/api/contracts/candles?symbol={symbol}&date={date_str}"

        headers = {
            "User-Agent": "QuantEngine/1.0",
            "Accept": "application/json"
        }
        try:
            from trading_engine.core.auth_2fa import create_session
            sess_token = create_session(user_agent="QuantEngine/1.0", client_ip="127.0.0.1")
            headers["Cookie"] = f"quant_session={sess_token}"
        except Exception:
            pass

        try:
            req = urllib.request.Request(
                url,
                headers=headers
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                if resp.status == 200:
                    raw = json.loads(resp.read().decode("utf-8"))
                    candles = raw.get("candles", []) if isinstance(raw, dict) else raw
                    if candles:
                        try:
                            cache_file.write_text(json.dumps(candles), encoding="utf-8")
                        except Exception:
                            pass
                        return candles
                    else:
                        # Only record missing if server explicitly confirms 200 OK with empty candle list
                        self._record_missing(cache_key)
        except Exception as e:
            # Do NOT record missing on network errors, timeouts, or 401s!
            logger.debug(f"[HistoricalDataClient] Failed fetching {url}: {e}")

        return []

    def _record_missing(self, cache_key: str):
        self._missing_cache.add(cache_key)
        try:
            self._missing_file.write_text(json.dumps(list(self._missing_cache)), encoding="utf-8")
        except Exception:
            pass

    def _load_local_data(
        self,
        symbol: str,
        start_date: Optional[str],
        end_date: Optional[str]
    ) -> pd.DataFrame:
        """
        Loads candles from local embedded storage (CSV or DuckDB) mapped per symbol.
        """
        sym_u = symbol.upper().strip()
        local_cand = None
        project_root = Path(__file__).resolve().parent.parent.parent
        
        if sym_u in ("NIFTY", "NIFTY50", "NIFTY 50"):
            local_cand = DEFAULT_LOCAL_CSV if DEFAULT_LOCAL_CSV.exists() else None
        elif "SENSEX" in sym_u or "BSESEN" in sym_u:
            local_cand = next((p for p in [
                project_root / "data" / "historical" / "SENSEX_1min_3years.csv",
                Path("/opt/quant-trade-copilot/data/historical/SENSEX_1min_3years.csv"),
            ] if p.exists()), None)
        elif "CRUDE" in sym_u:
            local_cand = next((p for p in [
                project_root / "data" / "historical" / "CRUDEOIL_1min_3years.csv",
                Path("/opt/quant-trade-copilot/data/historical/CRUDEOIL_1min_3years.csv"),
                project_root / "data" / "historical" / "CRUDEOIL_last_3days.csv",
            ] if p.exists()), None)
        elif "GOLD" in sym_u:
            local_cand = next((p for p in [
                project_root / "data" / "historical" / "GOLD_1min_3years.csv",
                Path("/opt/quant-trade-copilot/data/historical/GOLD_1min_3years.csv"),
            ] if p.exists()), None)
        elif "BANK" in sym_u or "CNXBAN" in sym_u:
            local_cand = next((p for p in [
                project_root / "data" / "historical" / "BANKNIFTY_1min_3years.csv",
                Path("/opt/quant-trade-copilot/data/historical/BANKNIFTY_1min_3years.csv"),
            ] if p.exists()), None)

        if local_cand and local_cand.exists():
            try:
                df = pd.read_csv(local_cand)
                df.columns = [c.lower().strip() for c in df.columns]
                ts_col = next((c for c in ["timestamp", "timestamps", "datetime", "date", "time"] if c in df.columns), None)
                if ts_col:
                    df["timestamp"] = pd.to_datetime(df[ts_col])
                else:
                    df["timestamp"] = pd.date_range("2026-01-01 09:15:00", periods=len(df), freq="1min")

                if start_date:
                    df = df[df["timestamp"] >= pd.to_datetime(start_date)]
                if end_date:
                    df = df[df["timestamp"] < pd.to_datetime(end_date) + timedelta(days=1)]

                return df.sort_values("timestamp").reset_index(drop=True)
            except Exception as e:
                logger.error(f"[HistoricalDataClient] Local CSV read failed: {e}")

        return pd.DataFrame()


# Global client singleton
historical_data_client = HistoricalDataClient()
