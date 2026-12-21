"""
ICICI Direct Breeze Broker Adapter
───────────────────────────────────
Full-featured broker integration for ICICI Direct Breeze API.
Handles authentication, 1-minute historical candle catch-up, quotes, and live feeds.
"""

import os
import sys
import time
import logging
from datetime import datetime, date, timedelta
from typing import Dict, List, Optional, Any, Callable, Tuple, Set

from trading_engine.core.keyvault import get_secret, get_breeze_credentials
from trading_engine.adapters.symbol_translator import to_breeze_params

logger = logging.getLogger("breeze_adapter")

# ── ICICI Direct Breeze API GTT Limits & Boundary Constraints (SSOT Locked) ────
# Empirically verified directly against ICICI Direct Breeze GTT API on live VPS:
BREEZE_GTT_MAX_TARGET_BOUNDARY: float = 20.0  # Max initial target delta above entry (pts) to stay inside exchange operating band
BREEZE_GTT_MAX_GAP: float = 40.0              # Max allowed spread between SL and Target (pts)
BREEZE_GTT_TICK_SIZE: float = 0.05            # Strict exchange tick size (triggers/limits must be multiples of 0.05)
BREEZE_GTT_TRAIL_STEP: float = 10.0           # Progressive trailing step (pts)

# Monkey-patch python-engineio client _write_loop to avoid aborting WebSocket on idle receive queue
try:
    import engineio.client
    def _safe_eio_write_loop(self):
        while self.state == 'connected':
            timeout = max(self.ping_interval, self.ping_timeout) + 5
            packets = None
            try:
                packets = [self.queue.get(timeout=timeout)]
            except self.queue_empty:
                if self.current_transport == 'websocket' and self.ws and getattr(self.ws, 'connected', False):
                    continue
                self.logger.error('packet queue is empty, aborting')
                break
            if packets == [None]:
                self.queue.task_done()
                packets = []
            else:
                while True:
                    try:
                        packets.append(self.queue.get(block=False))
                    except self.queue_empty:
                        break
                    if packets[-1] is None:
                        packets = packets[:-1]
                        self.queue.task_done()
                        break
            if not packets:
                break
            if self.current_transport == 'polling':
                from engineio import payload
                p = payload.Payload(packets=packets)
                r = self._send_request(
                    'POST', self.base_url, body=p.encode(),
                    headers={'Content-Type': 'text/plain'},
                    timeout=self.request_timeout)
                for pkt in packets:
                    self.queue.task_done()
                if r is None or isinstance(r, str):
                    self.logger.warning(r or 'Connection refused by the server, aborting')
                    break
                if r.status_code < 200 or r.status_code >= 300:
                    self.logger.warning('Unexpected status code %s in server response, aborting', r.status_code)
                    break
            else:
                try:
                    for pkt in packets:
                        encoded_packet = pkt.encode()
                        if pkt.binary:
                            self.ws.send_binary(encoded_packet)
                        else:
                            self.ws.send(encoded_packet)
                        self.queue.task_done()
                except Exception:
                    self.logger.warning('WebSocket connection was closed, aborting')
                    break
        self.logger.info('Exiting write loop task')
        self.write_loop_task = None

    engineio.client.Client._write_loop = _safe_eio_write_loop
except Exception:
    pass

_breeze_client = None


def _normalize_commodity_paise(val: float, sym: str) -> float:
    """
    Normalizes Breeze MCX socket prices which are broadcast in Paise.
    - Natural Gas: typical ₹150 - ₹600. In paise: 15,000 - 60,000. Any val > 1000 is in paise.
    - Crude Oil: typical ₹4,000 - ₹10,000. In paise: 400,000 - 1,000,000. Any val > 20,000 is in paise.
    - Gold / Silver: typical ₹60,000 - ₹120,000. In paise: 6,000,000 - 12,000,000. Any val > 200,000 is in paise.
    """
    if val <= 0:
        return 0.0
    s = (sym or "").upper()
    is_equity_idx = any(idx in s for idx in ("NIFTY", "BANKNIFTY", "SENSEX", "FINNIFTY"))
    is_mcx_option = (not is_equity_idx) and (
        any(tok in s for tok in (" CALL", " PUT", " CE", " PE"))
        or s.endswith(("CE", "PE"))
    )
    if is_mcx_option:
        # Breeze MCX option socket prices are always broadcast in Paise (e.g. 6570 -> ₹65.70)
        return round(val / 100.0, 2)
    if s in ("NATURALGAS", "NATGAS"):
        if val > 1000.0:
            return round(val / 100.0, 2)
    elif s in ("CRUDEOIL", "CRUDE"):
        if val > 20000.0:
            return round(val / 100.0, 2)
    elif s in ("GOLD", "GOLDM", "SILVER", "SILVERM"):
        if val > 200000.0:
            return round(val / 100.0, 2)
    elif val > 15000.0 and s not in ("NIFTY", "BANKNIFTY", "SENSEX"):
        return round(val / 100.0, 2)
    return round(val, 2)


def _safe_float(val, fallback: float = 0.0) -> float:
    if val is None or val in ("", "\x00", "None"):
        return fallback
    try:
        return float(val)
    except (ValueError, TypeError):
        return fallback


def _safe_int(val, fallback: int = 0) -> int:
    if val is None or val in ("", "\x00", "None"):
        return fallback
    try:
        return int(val)
    except (ValueError, TypeError):
        return fallback


class BreezeBrokerAdapter:
    """
    Adapter encapsulating ICICI Direct BreezeConnect SDK.
    """

    def __init__(self):
        self.client = None
        self.is_connected = False
        self._subscribed_symbols = set()
        self._tick_callbacks: List[Callable[[Dict[str, Any]], None]] = []
        self._token_to_symbol: Dict[str, str] = {}
        self._symbol_to_tokens: Dict[str, Tuple[str, str]] = {}
        self.ws_connected = False
        self._last_connect_attempt = 0.0
        self._connect_cooldown = 30.0
        self._limit_exceeded = False
        self._diag_log_day: str = ""
        self._diag_log_counts: Dict[str, int] = {}

    def _log_breeze_diag(self, case: str, data: dict, extra: str = ""):
        today_str = datetime.now().strftime("%Y-%m-%d")
        if self._diag_log_day != today_str:
            self._diag_log_day = today_str
            self._diag_log_counts.clear()
        cnt = self._diag_log_counts.get(case, 0)
        if cnt < 20:
            self._diag_log_counts[case] = cnt + 1
            logger.warning(f"🔍 [BreezeDiag:{case} #{cnt+1}] {extra} raw={data}")

    def reset(self):
        """Resets adapter state and clears connection cooldowns."""
        global _breeze_client
        _breeze_client = None
        self.client = None
        self.is_connected = False
        self._last_connect_attempt = 0.0
        self._limit_exceeded = False

    def is_configured(self) -> bool:
        """Returns True if all required Breeze credentials exist in KeyVault."""
        return get_breeze_credentials().is_configured

    def connect(self) -> Optional[Any]:
        """Initializes BreezeConnect and generates daily session."""
        global _breeze_client
        if _breeze_client is not None:
            self.client = _breeze_client
            self.is_connected = True
            return _breeze_client

        # Cooldown guard: prevent repeated rapid calls exhausting daily API quota
        now = time.time()
        cooldown = 120.0 if self._limit_exceeded else self._connect_cooldown
        if now - self._last_connect_attempt < cooldown:
            return None

        self._last_connect_attempt = now

        creds = get_breeze_credentials()
        if not creds.is_configured:
            logger.warning("BreezeBrokerAdapter: Incomplete credentials in KeyVault.")
            return None

        try:
            from breeze_connect import BreezeConnect
            import breeze_connect.breeze_connect as bc_module
            # Monkey-patch SocketEventBreeze.connect with resilient timeouts
            if hasattr(bc_module, "SocketEventBreeze"):
                def _resilient_socket_connect(s_self, hostname, is_ohlc_stream=False, strategy_flag=False):
                    if hasattr(s_self, "sio") and hasattr(s_self.sio, "eio"):
                        s_self.sio.eio.request_timeout = 30
                    auth = {"user": s_self.breeze.user_id, "token": s_self.breeze.session_key}
                    if is_ohlc_stream:
                        s_self.sio.connect(hostname, socketio_path="ohlcvstream", headers={"User-Agent": "python-socketio[client]/socket"}, auth=auth, transports="websocket", wait_timeout=30)
                    else:
                        s_self.sio.connect(hostname, headers={"User-Agent": "python-socketio[client]/socket"}, auth=auth, transports="websocket", wait_timeout=30)
                    s_self.sio.on("connect_error", s_self.my_connect_error)
                bc_module.SocketEventBreeze.connect = _resilient_socket_connect
        except ImportError:
            logger.error("BreezeBrokerAdapter: 'breeze-connect' package not installed.")
            return None

        try:
            breeze = BreezeConnect(api_key=creds.api_key)
            res = breeze.generate_session(api_secret=creds.api_secret, session_token=creds.session_token)
            logger.info(f"BreezeBrokerAdapter: Session generated: {res}")
            _breeze_client = breeze
            self.client = breeze
            self.is_connected = True
            self._limit_exceeded = False
            return breeze
        except Exception as e:
            err_str = str(e)
            if "Limit exceed" in err_str:
                self._limit_exceeded = True
                logger.error(f"BreezeBrokerAdapter: Daily API call limit exceeded on ICICI Direct Breeze API: {e}")
            else:
                logger.error(f"BreezeBrokerAdapter: Failed to generate session: {e}")
            self.is_connected = False
            return None

    def get_historical_candles(
        self,
        symbol: str,
        from_date: str,
        to_date: str,
        interval: str = "1minute"
    ) -> List[Dict[str, Any]]:
        """
        Fetches historical candles from Breeze API and converts to canonical format:
        [{ "time": unix_seconds, "open": float, "high": float, "low": float, "close": float, "volume": int }]
        """
        breeze = self.connect()
        if not breeze:
            return []

        params = to_breeze_params(symbol)
        if not params:
            logger.warning(f"BreezeBrokerAdapter: Could not parse symbol {symbol}")
            return []

        try:
            # Format dates to Breeze ISO format if needed
            from_iso = from_date if "T" in from_date else f"{from_date}T09:15:00.000Z"
            to_iso = to_date if "T" in to_date else f"{to_date}T15:30:00.000Z"

            raw_res = breeze.get_historical_data_v2(
                interval=interval,
                from_date=from_iso,
                to_date=to_iso,
                stock_code=params["stock_code"],
                exchange_code=params["exchange_code"],
                product_type=params["product_type"],
                strike_price=params["strike_price"],
                right=params["right"],
                expiry_date=params["expiry_date"]
            )

            if not raw_res or "Success" not in raw_res or not raw_res["Success"]:
                return []

            standardized = []
            for row in raw_res["Success"]:
                dt_str = row.get("datetime")
                if not dt_str:
                    continue
                # Parse datetime e.g. "2026-10-22 09:15:00"
                try:
                    dt = datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S")
                    ts = int(dt.timestamp())
                except Exception:
                    continue

                standardized.append({
                    "time": ts,
                    "open": float(row.get("open", 0.0)),
                    "high": float(row.get("high", 0.0)),
                    "low": float(row.get("low", 0.0)),
                    "close": float(row.get("close", 0.0)),
                    "volume": int(row.get("volume", 0)),
                })

            standardized.sort(key=lambda x: x["time"])
            return standardized
        except Exception as e:
            logger.error(f"BreezeBrokerAdapter: Historical candle fetch error for {symbol}: {e}")
            return []

    def get_quote(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Fetches live quote snapshot for a contract."""
        breeze = self.connect()
        if not breeze:
            return None

        params = to_breeze_params(symbol)
        if not params:
            return None

        try:
            req_kwargs = {
                "stock_code": params["stock_code"],
                "exchange_code": params["exchange_code"],
                "product_type": params["product_type"],
            }
            if params.get("product_type") == "options":
                req_kwargs["strike_price"] = params.get("strike_price")
                req_kwargs["right"] = params.get("right")
                req_kwargs["expiry_date"] = params.get("expiry_date")
            elif params.get("product_type") == "futures":
                req_kwargs["expiry_date"] = params.get("expiry_date")

            raw_quote = None
            if params.get("exchange_code") != "MCX":
                try:
                    raw_quote = breeze.get_quotes(**req_kwargs)
                except Exception:
                    raw_quote = None

            if not raw_quote or "Success" not in raw_quote or not raw_quote["Success"]:
                # Fallback: Query live option chain quotes for this strike if expiry date mismatched
                if params.get("product_type") == "options" and params.get("strike_price"):
                    try:
                        chain = breeze.get_option_chain_quotes(
                            stock_code=params["stock_code"],
                            exchange_code=params["exchange_code"],
                            product_type=params["product_type"],
                            strike_price=str(params["strike_price"]),
                            right=params["right"]
                        )
                        if chain and chain.get("Success"):
                            raw_quote = chain
                    except Exception:
                        pass

            if not raw_quote or "Success" not in raw_quote or not raw_quote["Success"]:
                # MCX Fallback: get_historical_data_v2 for latest 1-minute candle
                if params.get("exchange_code") == "MCX":
                    try:
                        to_dt = datetime.now().strftime("%Y-%m-%dT%H:%M:%S.000Z")
                        from_dt = (datetime.now() - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                        mcx_exp = req_kwargs.get("expiry_date")
                        if not mcx_exp:
                            if "CRUDE" in params["stock_code"]:
                                mcx_exp = "2026-11-19T06:00:00.000Z"
                            elif "GOLD" in params["stock_code"]:
                                mcx_exp = "2026-12-04T06:00:00.000Z"
                        hist = breeze.get_historical_data_v2(
                            interval="1minute",
                            from_date=from_dt,
                            to_date=to_dt,
                            stock_code=params["stock_code"],
                            exchange_code="MCX",
                            product_type=params.get("product_type", "futures"),
                            expiry_date=mcx_exp
                        )
                        if hist and hist.get("Success"):
                            last_c = hist["Success"][-1]
                            ltp = float(last_c.get("close", 0.0))
                            return {
                                "symbol": symbol,
                                "price": ltp,
                                "high": float(last_c.get("high", ltp)),
                                "low": float(last_c.get("low", ltp)),
                                "open": float(last_c.get("open", ltp)),
                                "close": ltp,
                                "volume": int(last_c.get("volume", 0)),
                                "timestamp": last_c.get("datetime") or datetime.now().isoformat()
                            }
                    except Exception as h_err:
                        logger.debug(f"BreezeBrokerAdapter: MCX candle quote fallback error: {h_err}")
                return None

            q = raw_quote["Success"][0]
            ltp = float(q.get("ltp") or q.get("last_traded_price") or 0.0)
            prev_c = float(q.get("previous_close") or q.get("close") or 0.0)
            chg_pct = float(q.get("ltp_percent_change") or 0.0)
            return {
                "symbol": symbol,
                "price": ltp,
                "high": float(q.get("high", 0.0) or ltp),
                "low": float(q.get("low", 0.0) or ltp),
                "open": float(q.get("open", 0.0) or ltp),
                "close": prev_c if prev_c > 0 else ltp,
                "prev_close": prev_c if prev_c > 0 else ltp,
                "change": float(q.get("absolute_change") or ((ltp - prev_c) if prev_c > 0 else 0.0)),
                "change_pct": chg_pct,
                "volume": int(q.get("total_quantity_traded", 0) or 0),
                "timestamp": datetime.now().isoformat()
            }
        except Exception as e:
            logger.error(f"BreezeBrokerAdapter: Quote error for {symbol}: {e}")
            return None

    def get_option_chain_snapshot(
        self,
        underlying: str,
        expiry: Optional[str] = None,
        strikes: Optional[List[float]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Fetches real option chain quotes (LTP, bid/ask, OI, volume) for an underlying
        from ICICI Breeze using batch `get_option_chain_quotes` (1 call per right CE/PE).
        """
        breeze = self.connect()
        if not breeze:
            return []

        from trading_engine.adapters.symbol_translator import STOCK_CODE_MAP, _get_exchange_for_underlying
        from trading_engine.quant_core.option_resolver import OptionResolver
        from trading_engine.web.contract_data_manager import push_to_price_bus

        und_u = underlying.strip().upper()
        stock_code = STOCK_CODE_MAP.get(und_u, und_u)
        exchange_code = _get_exchange_for_underlying(und_u, "options")
        if exchange_code == "MCX":
            # Breeze get_option_chain_quotes REST endpoint only accepts NFO/BFO; MCX streams via WebSocket
            return []
        if not expiry:
            expiry = OptionResolver.resolve_expiry_date(datetime.now(), und_u)
        exp_iso = f"{expiry[:10]}T06:00:00.000Z"
        strike_set = {float(s) for s in strikes} if strikes else None

        rows: List[Dict[str, Any]] = []
        for right_name, opt_type in (("Call", "CE"), ("Put", "PE")):
            try:
                resp = breeze.get_option_chain_quotes(
                    stock_code=stock_code,
                    exchange_code=exchange_code,
                    product_type="options",
                    expiry_date=exp_iso,
                    right=right_name,
                )
            except Exception as e:
                logger.warning(f"BreezeBrokerAdapter: Option chain snapshot error ({und_u} {right_name}): {e}")
                continue

            if not isinstance(resp, dict) or not resp.get("Success"):
                continue

            for q in resp["Success"]:
                stk = _safe_float(q.get("strike_price"))
                ltp = _safe_float(q.get("ltp") or q.get("last_traded_price"))
                if stk <= 0 or ltp <= 0:
                    continue
                if strike_set is not None and stk not in strike_set:
                    continue
                bid_px = _safe_float(q.get("best_bid_price") or q.get("bid_price"), ltp)
                ask_px = _safe_float(q.get("best_offer_price") or q.get("ask_price"), ltp)
                vol = _safe_int(q.get("total_quantity_traded") or q.get("volume"))
                oi = _safe_int(q.get("open_interest"))
                oi_chg = _safe_int(q.get("chnge_oi") or q.get("oi_change"))

                exp_disp = expiry[:10]
                try:
                    ed = datetime.strptime(expiry[:10], "%Y-%m-%d").date()
                    disp_sym = f"{und_u} {ed.day:02d} {ed.strftime('%b').upper()} {int(stk)} {opt_type}"
                except Exception:
                    disp_sym = f"{und_u} {int(stk)} {opt_type}"

                rows.append({
                    "symbol": disp_sym,
                    "underlying": und_u,
                    "expiry": exp_disp,
                    "strike": float(stk),
                    "option_type": opt_type,
                    "ltp": round(ltp, 2),
                    "bid_price": round(bid_px, 2),
                    "ask_price": round(ask_px, 2),
                    "volume": vol,
                    "oi": oi,
                    "oi_change": oi_chg,
                })
                push_to_price_bus(disp_sym, ltp)
        return rows

    def register_tick_callback(self, callback: Callable[[Dict[str, Any]], None]):
        """Registers a callback function to receive normalized live ticks from broker WebSocket."""
        if callback not in self._tick_callbacks:
            self._tick_callbacks.append(callback)

    def unregister_tick_callback(self, callback: Callable[[Dict[str, Any]], None]):
        """Unregisters a previously registered callback."""
        if callback in self._tick_callbacks:
            self._tick_callbacks.remove(callback)

    def start_websocket(self, on_tick_callback: Optional[Callable[[Dict[str, Any]], None]] = None) -> bool:
        """
        Connects to ICICI Direct Breeze streaming WebSocket.
        Subscribes to live price refresh feeds with ZERO REST calls.
        """
        breeze = self.connect()
        if not breeze:
            logger.warning("BreezeBrokerAdapter: Cannot start WebSocket, client not connected.")
            return False

        if on_tick_callback:
            self.register_tick_callback(on_tick_callback)

        try:
            # Ensure SecurityMaster token maps are loaded
            if not getattr(breeze, "stock_script_dict_list", None) or not breeze.stock_script_dict_list[0]:
                logger.info("BreezeBrokerAdapter: Loading security master script mappings...")
                breeze.get_stock_script_list()

            breeze.interval = "1minute"
            breeze.on_ticks = self._handle_incoming_breeze_tick

            # Resilient parse_data wrapper to catch SDK internal timestamp/float errors on commodities (wrap at most once)
            if not getattr(breeze, "_agy_resilient_parse_installed", False):
                orig_parse = breeze.parse_data
                def resilient_parse(raw):
                    try:
                        return orig_parse(raw)
                    except Exception:
                        if isinstance(raw, list) and len(raw) > 5:
                            sym = str(raw[0])
                            return {
                                "symbol": sym,
                                "last": raw[5] if len(raw) > 5 else 0,
                                "change": raw[5] if len(raw) > 5 else 0,
                                "open": raw[13] if len(raw) > 13 else 0,
                                "high": raw[14] if len(raw) > 14 else 0,
                                "low": raw[15] if len(raw) > 15 else 0,
                                "close": raw[12] if len(raw) > 12 else 0,
                                "volume": raw[4] if len(raw) > 4 else 0,
                                "exchange": "Commodity" if sym.startswith("6.") else "NSE",
                                "quotes": "Quotes Data"
                            }
                        return {}
                breeze.parse_data = resilient_parse
                breeze._agy_resilient_parse_installed = True

            # Track socket disconnect events so watchdog immediately detects dropped streams
            rate_handler = getattr(breeze, "sio_rate_refresh_handler", None)
            rate_sio = getattr(rate_handler, "sio", None)
            if rate_sio is not None and not getattr(rate_sio, "_agy_disconnect_bound", False):
                @rate_sio.on("disconnect")
                def _on_breeze_rate_disconnect():
                    self.ws_connected = False
                    logger.warning("BreezeBrokerAdapter: Rate-refresh Socket.IO disconnected; watchdog will reconnect.")
                    try:
                        rate_sio.disconnect()
                    except Exception:
                        pass
                rate_sio._agy_disconnect_bound = True

            if not self.is_ws_alive():
                try:
                    old_handler = getattr(breeze, "sio_rate_refresh_handler", None)
                    if old_handler and getattr(old_handler, "sio", None):
                        try:
                            old_handler.sio.disconnect()
                        except Exception:
                            pass
                    breeze.ws_disconnect()
                except Exception:
                    pass
                logger.info("BreezeBrokerAdapter: Initializing ws_connect() streaming socket...")
                breeze.ws_connect()
                self.ws_connected = True
                logger.info("BreezeBrokerAdapter: Broker WebSocket connected successfully.")

            # Re-subscribe any previously registered symbols (force watch() on fresh socket)
            for sym in list(self._subscribed_symbols):
                self.subscribe_feeds(sym, force_resubscribe=True)

            return True
        except Exception as e:
            logger.error(f"BreezeBrokerAdapter: Failed to start WebSocket stream: {e}")
            self.ws_connected = False
            return False

    def is_ws_alive(self) -> bool:
        """Returns True only when the underlying Breeze Socket.IO rate-refresh client is actively connected."""
        if not self.ws_connected or not self.client:
            return False
        handler = getattr(self.client, "sio_rate_refresh_handler", None)
        sio = getattr(handler, "sio", None)
        if sio is not None and hasattr(sio, "connected"):
            alive = bool(sio.connected)
            if not alive:
                self.ws_connected = False
            return alive
        return bool(self.ws_connected)

    def subscribe_feeds(self, symbol: str, force_resubscribe: bool = False) -> bool:
        """
        Subscribes to live feeds for a canonical symbol using WebSocket.
        Uses 0 REST API calls.
        """
        breeze = self.connect()
        if not breeze:
            return False

        symbol = symbol.strip().upper()
        if symbol in self._subscribed_symbols and symbol in self._symbol_to_tokens:
            if not force_resubscribe:
                return True
            try:
                handler = getattr(breeze, "sio_rate_refresh_handler", None)
                if handler:
                    quotes_tok, depth_tok = self._symbol_to_tokens[symbol]
                    handler.watch(quotes_tok)
                    if depth_tok:
                        handler.watch(depth_tok)
                    return True
            except Exception as exc:
                err_l = str(exc).lower()
                if "live stream" in err_l or "connected namespace" in err_l or "not connected" in err_l:
                    self.ws_connected = False
                logger.error(f"BreezeBrokerAdapter: Resubscribe error for {symbol}: {exc}")
                return False

        # Fast-path for spot & index futures
        if symbol in ("SENSEX", "BSESEN", "BSE:SENSEX", "BSE SENSEX"):
            quotes_tok = "1.1!SENSEX"
            depth_tok = "1.2!SENSEX"
            self._symbol_to_tokens[symbol] = (quotes_tok, depth_tok)
            self._token_to_symbol[quotes_tok] = "SENSEX"
            self._token_to_symbol["1.1!SENSEX"] = "SENSEX"
            self._token_to_symbol["1.2!SENSEX"] = "SENSEX"
            self._token_to_symbol["SENSEX"] = "SENSEX"
            self._token_to_symbol["BSE SENSEX"] = "SENSEX"
            if hasattr(breeze, "sio_rate_refresh_handler") and breeze.sio_rate_refresh_handler:
                breeze.sio_rate_refresh_handler.watch(quotes_tok)
            self._subscribed_symbols.add(symbol)
            logger.info(f"BreezeBrokerAdapter: Subscribed SENSEX spot feed (token={quotes_tok})")
            return True

        if symbol in ("NIFTY", "NIFTY 50", "NSE NIFTY"):
            quotes_tok = "4.1!NIFTY 50"
            depth_tok = "4.2!NIFTY 50"
            self._symbol_to_tokens[symbol] = (quotes_tok, depth_tok)
            self._token_to_symbol[quotes_tok] = "NIFTY"
            self._token_to_symbol["4.1!NIFTY 50"] = "NIFTY"
            self._token_to_symbol["4.2!NIFTY 50"] = "NIFTY"
            self._token_to_symbol["NIFTY 50"] = "NIFTY"
            self._token_to_symbol["NIFTY"] = "NIFTY"
            if hasattr(breeze, "sio_rate_refresh_handler") and breeze.sio_rate_refresh_handler:
                breeze.sio_rate_refresh_handler.watch(quotes_tok)
            self._subscribed_symbols.add(symbol)
            logger.info(f"BreezeBrokerAdapter: Subscribed NIFTY 50 spot feed (token={quotes_tok})")
            return True

        if symbol in ("BANKNIFTY", "NIFTY BANK"):
            quotes_tok = "4.1!NIFTY BANK"
            depth_tok = "4.2!NIFTY BANK"
            self._symbol_to_tokens[symbol] = (quotes_tok, depth_tok)
            self._token_to_symbol[quotes_tok] = "BANKNIFTY"
            self._token_to_symbol["4.1!NIFTY BANK"] = "BANKNIFTY"
            self._token_to_symbol["4.2!NIFTY BANK"] = "BANKNIFTY"
            self._token_to_symbol["NIFTY BANK"] = "BANKNIFTY"
            self._token_to_symbol["BANKNIFTY"] = "BANKNIFTY"
            if hasattr(breeze, "sio_rate_refresh_handler") and breeze.sio_rate_refresh_handler:
                breeze.sio_rate_refresh_handler.watch(quotes_tok)
            self._subscribed_symbols.add(symbol)
            logger.info(f"BreezeBrokerAdapter: Subscribed BANKNIFTY spot feed (token={quotes_tok})")
            return True

        if symbol in ("NIFTY-I", "NIFTY I", "NIFTY_I", "NIFTY FUT", "NIFTYFUT"):
            if not getattr(breeze, "stock_script_dict_list", None) or not breeze.stock_script_dict_list[0]:
                breeze.get_stock_script_list()
            d = getattr(breeze, "stock_script_dict_list", [{}, {}, {}, {}, {}])[4]
            fut_matches = []
            today_d = date.today()
            for k, v in d.items():
                if k.startswith("FUT-NIFTY-"):
                    # Expected format: FUT-NIFTY-29-Dec-2026
                    exp_part = k[len("FUT-NIFTY-"):]
                    try:
                        exp_dt = datetime.strptime(exp_part, "%d-%b-%Y").date()
                    except Exception:
                        exp_dt = date.max
                    if exp_dt >= today_d:
                        fut_matches.append((exp_dt, k, v))
            fut_matches.sort(key=lambda x: x[0])
            if fut_matches:
                _, fut_name, fut_code = fut_matches[0]
                quotes_tok = f"4.1!{fut_code}"
                depth_tok = f"4.2!{fut_code}"
                self._symbol_to_tokens[symbol] = (quotes_tok, depth_tok)
                self._token_to_symbol[quotes_tok] = "NIFTY-I"
                self._token_to_symbol[depth_tok] = "NIFTY-I"
                self._token_to_symbol[str(fut_code)] = "NIFTY-I"
                self._token_to_symbol[fut_name] = "NIFTY-I"
                if hasattr(breeze, "sio_rate_refresh_handler") and breeze.sio_rate_refresh_handler:
                    breeze.sio_rate_refresh_handler.watch(quotes_tok)
                    breeze.sio_rate_refresh_handler.watch(depth_tok)
                self._subscribed_symbols.add(symbol)
                logger.info(f"BreezeBrokerAdapter: Subscribed NIFTY-I near-month future {fut_name} (quotes={quotes_tok}, depth={depth_tok})")
                return True

        if symbol in ("CRUDEOIL", "CRUDE", "MCX:CRUDEOIL"):
            quotes_tok = "6.1!573422"
            depth_tok = "6.2!573422"
            self._symbol_to_tokens[symbol] = (quotes_tok, depth_tok)
            self._token_to_symbol[quotes_tok] = "CRUDEOIL"
            self._token_to_symbol[depth_tok] = "CRUDEOIL"
            self._token_to_symbol["573422"] = "CRUDEOIL"
            self._token_to_symbol["6.1!573422"] = "CRUDEOIL"
            self._token_to_symbol["6.2!573422"] = "CRUDEOIL"
            if hasattr(breeze, "sio_rate_refresh_handler") and breeze.sio_rate_refresh_handler:
                breeze.sio_rate_refresh_handler.watch(quotes_tok)
            self._subscribed_symbols.add(symbol)
            logger.info(f"BreezeBrokerAdapter: Subscribed CRUDEOIL near future feed (token={quotes_tok})")
            return True

        if symbol in ("NATURALGAS", "NATGAS", "MCX:NATURALGAS"):
            quotes_tok = "6.1!574319"
            depth_tok = "6.2!574319"
            self._symbol_to_tokens[symbol] = (quotes_tok, depth_tok)
            self._token_to_symbol[quotes_tok] = "NATURALGAS"
            self._token_to_symbol[depth_tok] = "NATURALGAS"
            self._token_to_symbol["574319"] = "NATURALGAS"
            self._token_to_symbol["6.1!574319"] = "NATURALGAS"
            self._token_to_symbol["6.2!574319"] = "NATURALGAS"
            if hasattr(breeze, "sio_rate_refresh_handler") and breeze.sio_rate_refresh_handler:
                breeze.sio_rate_refresh_handler.watch(quotes_tok)
            self._subscribed_symbols.add(symbol)
            logger.info(f"BreezeBrokerAdapter: Subscribed NATURALGAS near future feed (token={quotes_tok})")
            return True

        params = to_breeze_params(symbol)
        if not params:
            logger.warning(f"BreezeBrokerAdapter: Could not parse symbol {symbol} for subscription.")
            return False

        try:
            # Format expiry date for security master: DD-Mon-YYYY (e.g. 29-Oct-2026)
            expiry_str = ""
            from trading_engine.adapters.symbol_translator import parse_canonical_symbol
            parsed = parse_canonical_symbol(symbol)
            if parsed and parsed.get("expiry_date"):
                expiry_str = parsed["expiry_date"].strftime("%d-%b-%Y")

            breeze.interval = "1minute"
            quotes_tok, depth_tok = breeze.get_stock_token_value(
                exchange_code=params["exchange_code"],
                stock_code=params["stock_code"],
                product_type=params["product_type"],
                expiry_date=expiry_str,
                strike_price=str(params["strike_price"]),
                right=params["right"],
                get_exchange_quotes=True,
                get_market_depth=True
            )

            if isinstance(quotes_tok, Exception) or not quotes_tok or "False" in str(quotes_tok):
                # Resilient fallback from breeze.stock_script_dict_list
                exc = params.get("exchange_code", "NFO").upper()
                if exc == "MCX":
                    idx = 3
                    prefix_code = "6."
                elif exc == "BFO":
                    idx = 5
                    prefix_code = "8."
                else:
                    idx = 4
                    prefix_code = "4."
                stk = params["stock_code"]
                strike_val = str(int(float(params["strike_price"]))) if params.get("strike_price") else "0"
                r_code = "CE" if "call" in str(params.get("right", "")).lower() else "PE"

                # Fast O(1) indexed lookup instead of 200,000-key linear scan
                if not hasattr(self, "_script_dict_indices"):
                    self._script_dict_indices = {}
                if idx not in self._script_dict_indices:
                    index_map = {}
                    script_dict = getattr(breeze, "stock_script_dict_list", [{},{},{},{},{},{}])[idx]
                    for k, v in script_dict.items():
                        parts = k.split("-")
                        if len(parts) >= 6 and parts[0] == "OPT":
                            s_name = parts[1]
                            exp = "-".join(parts[2:-2])
                            s_strk = parts[-2]
                            s_rc = parts[-1]
                            map_key = (s_name, s_strk, s_rc)
                            if map_key not in index_map:
                                index_map[map_key] = []
                            index_map[map_key].append((exp, v))
                    self._script_dict_indices[idx] = index_map

                index_map = self._script_dict_indices.get(idx, {})
                matches = index_map.get((stk, strike_val, r_code), [])

                chosen_token = None
                if matches and expiry_str:
                    for exp, v in matches:
                        if expiry_str.lower() in exp.lower():
                            chosen_token = v
                            break

                # Fallback when Breeze SecurityMaster CSV is missing an active weekly expiry (e.g. 22-Dec-2026):
                # derive the NSE/BSE exchange token directly from symbol_master (`instrument_token >> 8`).
                if not chosen_token and parsed and parsed.get("expiry_date") and exc in ("NFO", "BFO"):
                    try:
                        from sqlalchemy import create_engine as _create_eng, text as _sa_text
                        if not hasattr(self, "_sm_db_engine") or self._sm_db_engine is None:
                            _db_url = os.environ.get("DB_URL") or os.environ.get("DATABASE_URL") or "postgresql+psycopg2://postgres:postgres@localhost:5432/trading"
                            self._sm_db_engine = _create_eng(_db_url, connect_args={"connect_timeout": 2})
                        eng = self._sm_db_engine
                        if eng is not None:
                            seg = "NFO-OPT" if exc == "NFO" else "BFO-OPT"
                            exp_iso_d = parsed["expiry_date"].strftime("%Y-%m-%d")
                            with eng.connect() as conn:
                                row = conn.execute(
                                    _sa_text("""
                                        SELECT symbol_id FROM symbol_master
                                        WHERE underlying = :u AND expiry = :e
                                          AND strike = :s AND option_type = :t
                                          AND segment = :seg
                                        LIMIT 1
                                    """),
                                    {"u": stk, "e": exp_iso_d, "s": float(strike_val), "t": r_code, "seg": seg},
                                ).fetchone()
                                if row and row[0]:
                                    chosen_token = str(int(row[0]) >> 8)
                                    logger.info(f"BreezeBrokerAdapter: Resolved {symbol} via symbol_master exchange_token={chosen_token}")
                    except Exception as sm_err:
                        logger.warning(f"BreezeBrokerAdapter: symbol_master token fallback error for {symbol}: {sm_err}")

                if chosen_token:
                    quotes_tok = f"{prefix_code}1!{chosen_token}"
                    depth_tok = f"{prefix_code}2!{chosen_token}"
                    logger.info(f"BreezeBrokerAdapter: Resiliently matched token for {symbol} -> {quotes_tok}")
                else:
                    logger.warning(f"BreezeBrokerAdapter: get_stock_token_value error for {symbol}: {quotes_tok}")
                    return False

            # Store bidirectional mapping
            self._symbol_to_tokens[symbol] = (str(quotes_tok), str(depth_tok))
            self._token_to_symbol[str(quotes_tok)] = symbol
            if depth_tok:
                self._token_to_symbol[str(depth_tok)] = symbol
            if "!" in str(quotes_tok):
                self._token_to_symbol[str(quotes_tok).split("!")[-1]] = symbol

            if hasattr(breeze, "sio_rate_refresh_handler") and breeze.sio_rate_refresh_handler:
                breeze.sio_rate_refresh_handler.watch(quotes_tok)
                if depth_tok:
                    breeze.sio_rate_refresh_handler.watch(depth_tok)

            self._subscribed_symbols.add(symbol)
            logger.info(f"BreezeBrokerAdapter: Subscribed to WebSocket feeds for {symbol} (token={quotes_tok})")
            return True
        except Exception as e:
            err_l = str(e).lower()
            if "live stream" in err_l or "connected namespace" in err_l or "not connected" in err_l:
                self.ws_connected = False
            logger.error(f"BreezeBrokerAdapter: Exception subscribing to {symbol}: {e}")
            return False

    def unsubscribe_feeds(self, symbol: str) -> bool:
        """Unsubscribes from WebSocket feeds for a canonical symbol."""
        breeze = self.connect()
        if not breeze:
            return False

        symbol = symbol.strip().upper()
        tokens = self._symbol_to_tokens.pop(symbol, None)
        self._subscribed_symbols.discard(symbol)

        if tokens and hasattr(breeze, "sio_rate_refresh_handler") and breeze.sio_rate_refresh_handler:
            quotes_tok, depth_tok = tokens
            try:
                breeze.sio_rate_refresh_handler.unwatch(quotes_tok)
                if depth_tok:
                    breeze.sio_rate_refresh_handler.unwatch(depth_tok)
                self._token_to_symbol.pop(str(quotes_tok), None)
                if depth_tok:
                    self._token_to_symbol.pop(str(depth_tok), None)
            except Exception as e:
                logger.error(f"BreezeBrokerAdapter: Error unwatching {symbol}: {e}")

        logger.info(f"BreezeBrokerAdapter: Unsubscribed from {symbol}")
        return True

    def _handle_incoming_breeze_tick(self, data: Dict[str, Any]):
        """
        Receives real-time streaming tick dict from Breeze socket.io client.
        Normalizes tick and dispatches immediately to all registered callbacks with 0 latency.
        """
        if not data or not isinstance(data, dict):
            return

        # 1. Resolve canonical symbol
        sym_token = str(data.get("symbol") or "")
        token_num = sym_token.split("!")[-1] if "!" in sym_token else sym_token
        canonical_symbol = self._token_to_symbol.get(sym_token) or self._token_to_symbol.get(token_num)

        if not canonical_symbol:
            if sym_token in ("BSE SENSEX", "SENSEX", "BSESEN", "1.1!SENSEX"):
                canonical_symbol = "SENSEX"
            elif sym_token in ("NSE NIFTY", "NIFTY 50", "NIFTY", "4.1!NIFTY 50"):
                canonical_symbol = "NIFTY"
            elif sym_token in ("NIFTY BANK", "BANKNIFTY", "4.1!NIFTY BANK"):
                canonical_symbol = "BANKNIFTY"
            elif sym_token.startswith("6.") or data.get("exchange") == "Commodity":
                stk_name = str(data.get("stock_name") or data.get("stock_code") or "").lower()
                if "crude" in stk_name or "573422" in sym_token:
                    canonical_symbol = "CRUDEOIL"
                elif "natgas" in stk_name or "natural" in stk_name or "574319" in sym_token:
                    canonical_symbol = "NATURALGAS"
                elif "goldm" in stk_name or "goldm" in sym_token.lower():
                    canonical_symbol = "GOLDM"
                elif "gold" in stk_name or "gold" in sym_token.lower():
                    canonical_symbol = "GOLD"
                elif "silverm" in stk_name or "silverm" in sym_token.lower():
                    canonical_symbol = "SILVERM"
                elif "silver" in stk_name or "silver" in sym_token.lower():
                    canonical_symbol = "SILVER"
                else:
                    canonical_symbol = stk_name.upper() if stk_name else "COMMODITY"
            else:
                stk_name = data.get("stock_name") or data.get("stock_code")
                prod = str(data.get("product_type") or "").lower()
                if not prod and "nifty" in str(stk_name or sym_token).lower():
                    self._log_breeze_diag("missing_product_type", data, f"sym_token={sym_token}")
                if "future" in prod and "nifty" in str(stk_name).lower():
                    canonical_symbol = "NIFTY-I"
                else:
                    strike = data.get("strike_price")
                    right = data.get("right")
                    exp = data.get("expiry_date")
                    if stk_name and strike and right:
                        from trading_engine.adapters.symbol_translator import to_canonical_symbol
                        canonical_symbol = to_canonical_symbol(stk_name, strike, right, exp)
                    elif stk_name:
                        canonical_symbol = stk_name
                        if "nifty" in str(stk_name).lower():
                            self._log_breeze_diag("untagged_stk_name", data, f"canonical={canonical_symbol}")

        if not canonical_symbol:
            return

        # 2. Check for pure .2 Market Depth packet (Best-5 bid/offer ladder) before LTP filtering
        #    Breeze depth packets have `quotes == "Market Depth"` and a `depth` list without `last`.
        is_commodity = (data.get("exchange") == "Commodity" or sym_token.startswith("6.") or canonical_symbol in ("CRUDEOIL", "NATURALGAS", "GOLDM", "SILVERM", "GOLD", "SILVER"))
        raw_depth = data.get("depth")
        if isinstance(raw_depth, list) and (data.get("quotes") == "Market Depth" or ".2!" in sym_token):
            bids = []
            asks = []
            for idx, lvl in enumerate(raw_depth, start=1):
                if not isinstance(lvl, dict):
                    continue
                bp_raw = _safe_float(lvl.get(f"BestBuyRate-{idx}"))
                bq_raw = _safe_int(lvl.get(f"BestBuyQty-{idx}"))
                bo_raw = _safe_int(lvl.get(f"BuyNoOfOrders-{idx}"))
                sp_raw = _safe_float(lvl.get(f"BestSellRate-{idx}"))
                sq_raw = _safe_int(lvl.get(f"BestSellQty-{idx}"))
                so_raw = _safe_int(lvl.get(f"SellNoOfOrders-{idx}"))
                if is_commodity:
                    bp_raw = _normalize_commodity_paise(bp_raw, canonical_symbol) if bp_raw > 0 else 0.0
                    sp_raw = _normalize_commodity_paise(sp_raw, canonical_symbol) if sp_raw > 0 else 0.0
                if bp_raw > 0 or bq_raw > 0:
                    bids.append({"p": round(bp_raw, 2), "q": bq_raw, "o": bo_raw})
                if sp_raw > 0 or sq_raw > 0:
                    asks.append({"p": round(sp_raw, 2), "q": sq_raw, "o": so_raw})

            if bids or asks:
                depth_packet = {
                    "packet_type": "depth",
                    "symbol": canonical_symbol,
                    "bids": bids,
                    "asks": asks,
                    "total_buy_qty": _safe_int(data.get("totalBuyQt") or data.get("TotalBuyQnt")),
                    "total_sell_qty": _safe_int(data.get("totalSellQ") or data.get("TotalSellQnt")),
                    "ltp": round(_safe_float(data.get("last")), 2) if data.get("last") else 0.0,
                    "exchange_ts": str(data.get("time") or data.get("ltt") or ""),
                    "timestamp": datetime.now().isoformat(),
                    "source": "breeze_websocket",
                    "source_broker": "breeze",
                }
                for cb in list(self._tick_callbacks):
                    try:
                        cb(depth_packet)
                    except Exception as e:
                        logger.error(f"BreezeBrokerAdapter: Error in depth listener callback: {e}")
            return

        # 3. Extract price & top-of-book / trade-flow fields (.1 Quotes Data)
        raw_last = data.get("last")
        raw_change = data.get("change")

        if is_commodity:
            # In Breeze MCX Commodity socket, price is in change, last, or bPrice in paise
            if raw_change and str(raw_change) not in ("0", "\x00", "None"):
                ltp = _normalize_commodity_paise(_safe_float(raw_change), canonical_symbol)
            elif raw_last and str(raw_last) not in ("0", "\x00", "None"):
                ltp = _normalize_commodity_paise(_safe_float(raw_last), canonical_symbol)
            else:
                ltp = _normalize_commodity_paise(_safe_float(data.get("bPrice") or data.get("sPrice")), canonical_symbol)
        else:
            raw_ltp_field = raw_last or data.get("last_trade_price")
            ltp = _safe_float(raw_ltp_field or data.get("close"))
            if not raw_ltp_field and ltp > 0 and "nifty" in str(canonical_symbol).lower():
                self._log_breeze_diag("close_fallback", data, f"canonical={canonical_symbol} close={ltp}")

        if abs(ltp - 23053.1) < 1e-4:
            self._log_breeze_diag("placeholder_23053_1", data, f"canonical={canonical_symbol}")

        if ltp <= 0:
            return

        vol = _safe_int(data.get("ttq") or data.get("total_traded_volume") or data.get("volume"))
        oi = _safe_int(data.get("OI") or data.get("open_interest_value") or data.get("open_interest"))

        if is_commodity:
            high = _normalize_commodity_paise(_safe_float(data.get("high"), ltp), canonical_symbol)
            if high < ltp:
                high = ltp

            low = _normalize_commodity_paise(_safe_float(data.get("low"), ltp), canonical_symbol)
            if low <= 0 or low > ltp:
                low = ltp

            open_px = _normalize_commodity_paise(_safe_float(data.get("open"), ltp), canonical_symbol)
            if open_px <= 0:
                open_px = ltp

            close_raw = data.get("previous_close") or data.get("close") or data.get("ClosePrice")
            close_px = _normalize_commodity_paise(_safe_float(close_raw, 0.0), canonical_symbol)
            if close_px <= 0:
                close_px = 0.0

            bid_price = _normalize_commodity_paise(_safe_float(data.get("bPrice"), ltp), canonical_symbol)
            ask_price = _normalize_commodity_paise(_safe_float(data.get("sPrice"), ltp), canonical_symbol)
        else:
            high = _safe_float(data.get("high"), ltp)
            low = _safe_float(data.get("low"), ltp)
            open_px = _safe_float(data.get("open"), ltp)
            close_raw = data.get("previous_close") or data.get("close") or data.get("ClosePrice")
            close_px = _safe_float(close_raw, 0.0)
            bid_price = _safe_float(data.get("bPrice"), ltp)
            ask_price = _safe_float(data.get("sPrice"), ltp)

        ltt = data.get("ltt") or data.get("last_traded_time") or ""
        top_bid_qty = _safe_int(data.get("bQty"))
        top_ask_qty = _safe_int(data.get("sQty"))
        total_buy_qty = _safe_int(data.get("totalBuyQt") or data.get("TotalBuyQnt"))
        total_sell_qty = _safe_int(data.get("totalSellQ") or data.get("TotalSellQnt"))
        # Backward-compat aliases for daemons expecting buy_qty/sell_qty
        buy_qty = total_buy_qty or top_bid_qty
        sell_qty = total_sell_qty or top_ask_qty

        ltq = _safe_int(data.get("ltq") or data.get("last_trade_quantity"))
        atp_raw = _safe_float(data.get("avgPrice") or data.get("weighted_average"))
        if is_commodity and atp_raw > 0:
            atp_val = _normalize_commodity_paise(atp_raw, canonical_symbol)
        else:
            atp_val = atp_raw
        turnover = _safe_float(data.get("ttv") or data.get("TotalTradedValue"))
        oi_change = _safe_int(data.get("CHNGOI") or data.get("chnge_oi"))
        prev_oi = (oi - oi_change) if (oi > 0 and data.get("CHNGOI") is not None) else 0

        chg_abs = _safe_float(data.get("absolute_change") or data.get("change"))
        chg_pct = _safe_float(data.get("percentage_change"))
        if chg_abs == 0.0 and close_px > 0:
            chg_abs = round(ltp - close_px, 2)
            if chg_pct == 0.0:
                chg_pct = round((chg_abs / close_px) * 100.0, 2)

        tick_packet = {
            "symbol": canonical_symbol,
            "price": round(ltp, 2),
            "volume": vol,
            "ltq": ltq,
            "oi": oi,
            "oi_change": oi_change,
            "prev_oi": prev_oi,
            "atp": round(atp_val, 2) if atp_val > 0 else 0.0,
            "turnover": turnover if turnover > 0 else 0.0,
            "high": round(high, 2),
            "low": round(low, 2),
            "open": round(open_px, 2),
            "close": round(close_px, 2) if close_px > 0 else 0.0,
            "prev_close": round(close_px, 2) if close_px > 0 else 0.0,
            "change": chg_abs,
            "change_pct": chg_pct,
            "buy_qty": buy_qty,
            "sell_qty": sell_qty,
            "bid_qty": top_bid_qty,
            "ask_qty": top_ask_qty,
            "total_buy_qty": total_buy_qty,
            "total_sell_qty": total_sell_qty,
            "bid_price": round(bid_price, 2),
            "ask_price": round(ask_price, 2),
            "exchange_ts": str(ltt) if ltt else "",
            "timestamp": str(ltt) if ltt else datetime.now().isoformat(),
            "source": "breeze_websocket",
            "source_broker": "breeze",
        }

        # 3. Zero-latency dispatch to listeners
        for cb in list(self._tick_callbacks):
            try:
                cb(tick_packet)
            except Exception as e:
                logger.error(f"BreezeBrokerAdapter: Error in tick listener callback: {e}")

    def get_order_fill_price(
        self,
        exchange_code: str,
        order_id: str,
        max_retries: int = 5,
        retry_delay: float = 0.35
    ) -> Tuple[float, str]:
        """
        Polls ICICI Direct Breeze order detail and trade book to get confirmed average execution fill price.
        Returns: (average_fill_price, order_status)
        """
        if not self.is_connected or not self.client:
            self.connect()
        if not self.client or not order_id:
            return 0.0, "UNKNOWN"

        exec_price = 0.0
        status = "PENDING"
        for attempt in range(max_retries):
            try:
                time.sleep(retry_delay)
                detail = self.client.get_order_detail(exchange_code=exchange_code, order_id=str(order_id))
                if isinstance(detail, dict) and detail.get("Success"):
                    order_recs = detail["Success"]
                    if isinstance(order_recs, list) and len(order_recs) > 0:
                        rec = order_recs[0]
                        avg_px = _safe_float(rec.get("average_price"), 0.0)
                        status = str(rec.get("status") or "").strip()
                        if avg_px > 0:
                            exec_price = avg_px
                            logger.info(f"🎯 [BREEZE FILL RECONCILED] OrderID: {order_id} | Status: {status} | AvgPrice: ₹{exec_price:.2f}")
                            return exec_price, status
            except Exception as e:
                logger.warning(f"Breeze order detail poll {attempt+1}/{max_retries} error for {order_id}: {e}")

        # Secondary check: Trade list for exact trade book average cost
        try:
            today_str = datetime.now().strftime("%Y-%m-%d")
            t_res = self.client.get_trade_list(from_date=today_str, to_date=today_str, exchange_code=exchange_code)
            if isinstance(t_res, dict) and t_res.get("Success"):
                for t in t_res["Success"]:
                    if str(t.get("order_id")) == str(order_id):
                        avg_cost = _safe_float(t.get("average_cost") or t.get("price"), 0.0)
                        if avg_cost > 0:
                            exec_price = avg_cost
                            logger.info(f"🎯 [BREEZE TRADE BOOK RECONCILED] OrderID: {order_id} | AvgCost: ₹{exec_price:.2f}")
                            return exec_price, status or "Executed"
        except Exception as te:
            logger.debug(f"Breeze trade list fallback error for {order_id}: {te}")

        return exec_price, status

    def place_gtt_order(
        self,
        stock_code: str,
        exchange_code: str,
        product: str,
        quantity: int,
        expiry_date: str,
        right: str,
        strike_price: Any,
        trigger_price: float,
        limit_price: Optional[float] = None,
        leg_type: str = "Stoploss",
        action: str = "Sell",
        index_or_stock: str = "index"
    ) -> Dict[str, Any]:
        """
        Places a native ICICI Direct GTT order for Stop-Loss or Target protection.
        Eliminates slippage by allowing the exchange to trigger exits automatically.
        """
        if not self.is_connected or not self.client:
            self.connect()
        if not self.client:
            return {"status": "error", "message": "Breeze client not connected"}

        # Strictly enforce 0.05 tick size multiple required by ICICI Direct Breeze API
        trig_px = round(round(float(trigger_price) / 0.05) * 0.05, 2)
        if limit_price is None:
            # Set limit price slightly beyond trigger to ensure fill on fast moves
            if action.lower() == "sell":
                lmt_px = round(round(max(0.05, trig_px - 0.50) / 0.05) * 0.05, 2)
            else:
                lmt_px = round(round((trig_px + 0.50) / 0.05) * 0.05, 2)
        else:
            lmt_px = round(round(float(limit_price) / 0.05) * 0.05, 2)

        leg_title = "Stoploss" if "stop" in leg_type.lower() else "Target"
        act_title = "Sell" if action.lower() == "sell" else "Buy"

        exp_str = str(expiry_date) if expiry_date else ""

        order_details = [
            {
                "gtt_leg_type": leg_title,
                "action": act_title,
                "trigger_price": trig_px,
                "limit_price": lmt_px
            }
        ]

        logger.info(
            f"🛡️ [BREEZE GTT DISPATCH] {leg_title} | Stock={stock_code} | Exch={exchange_code} | "
            f"Qty={quantity} | Trigger=₹{trig_px:.2f} | Limit=₹{lmt_px:.2f}"
        )

        try:
            res = self.client.gtt_single_leg_place_order(
                exchange_code=exchange_code,
                stock_code=stock_code,
                product=product.lower(),
                quantity=str(quantity),
                expiry_date=exp_str,
                right=right.capitalize() if right else "",
                strike_price=str(strike_price) if strike_price else "",
                gtt_type="single",
                index_or_stock=index_or_stock.lower(),
                order_details=order_details
            )
            if isinstance(res, dict) and res.get("Status") == 200 and res.get("Success"):
                succ = res["Success"]
                gid = str(succ.get("gtt_order_id") or succ.get("order_id") or "")
                msg = str(succ.get("message") or "GTT Order Placed Successfully")
                logger.info(f"✅ [BREEZE GTT PLACED] GTT_ID: {gid} | {leg_title} @ ₹{trig_px:.2f} | {msg}")
                return {
                    "status": "success",
                    "gtt_order_id": gid,
                    "leg_type": leg_title,
                    "trigger_price": trig_px,
                    "limit_price": lmt_px,
                    "message": msg,
                    "raw": res
                }
            else:
                err = str(res.get("Error") or res.get("message") or res) if isinstance(res, dict) else str(res)
                logger.error(f"❌ [BREEZE GTT REJECTED] {err}")
                return {"status": "error", "message": err, "raw": res}
        except Exception as exc:
            logger.exception(f"❌ [BREEZE GTT EXCEPTION] {exc}")
            return {"status": "error", "message": str(exc)}

    def modify_gtt_order(
        self,
        exchange_code: str,
        gtt_order_id: str,
        trigger_price: float,
        limit_price: Optional[float] = None,
        leg_type: str = "Stoploss",
        action: str = "Sell"
    ) -> Dict[str, Any]:
        """
        Modifies trigger price on an active ICICI Direct GTT order (e.g. for dynamic trailing stop-loss).
        """
        if not self.is_connected or not self.client:
            self.connect()
        if not self.client or not gtt_order_id:
            return {"status": "error", "message": "Client not connected or invalid GTT order ID"}

        trig_px = round(round(float(trigger_price) / 0.05) * 0.05, 2)
        lmt_px = round(round(max(0.05, trig_px - 0.50) / 0.05) * 0.05, 2) if limit_price is None else round(round(float(limit_price) / 0.05) * 0.05, 2)
        leg_title = "Stoploss" if "stop" in leg_type.lower() else "Target"
        act_title = "Sell" if action.lower() == "sell" else "Buy"

        order_details = [
            {
                "gtt_leg_type": leg_title,
                "action": act_title,
                "trigger_price": trig_px,
                "limit_price": lmt_px
            }
        ]

        logger.info(f"🔄 [BREEZE GTT MODIFY DISPATCH] GTT_ID: {gtt_order_id} | New Trigger=₹{trig_px:.2f}")
        try:
            res = self.client.gtt_single_leg_modify_order(
                exchange_code=exchange_code,
                gtt_order_id=str(gtt_order_id),
                gtt_type="single",
                order_details=order_details
            )
            if isinstance(res, dict) and res.get("Status") == 200 and res.get("Success"):
                succ = res["Success"]
                msg = str(succ.get("message") or "Order Modified Successfully")
                logger.info(f"✅ [BREEZE GTT MODIFIED] GTT_ID: {gtt_order_id} | New Trigger: ₹{trig_px:.2f}")
                return {"status": "success", "gtt_order_id": gtt_order_id, "trigger_price": trig_px, "message": msg}
            else:
                err = str(res.get("Error") or res.get("message") or res) if isinstance(res, dict) else str(res)
                logger.warning(f"⚠️ [BREEZE GTT MODIFY FAILED] {err}")
                return {"status": "error", "message": err, "raw": res}
        except Exception as exc:
            logger.warning(f"⚠️ [BREEZE GTT MODIFY EXCEPTION] {exc}")
            return {"status": "error", "message": str(exc)}

    def cancel_gtt_order(self, exchange_code: str, gtt_order_id: str) -> Dict[str, Any]:
        """
        Cancels an active ICICI Direct GTT order upon position closure or manual square-off.
        """
        if not self.is_connected or not self.client:
            self.connect()
        if not self.client or not gtt_order_id:
            return {"status": "error", "message": "Client not connected or invalid GTT order ID"}

        logger.info(f"🛑 [BREEZE GTT CANCEL DISPATCH] GTT_ID: {gtt_order_id} | Exch: {exchange_code}")
        try:
            res = self.client.gtt_single_leg_cancel_order(
                exchange_code=exchange_code,
                gtt_order_id=str(gtt_order_id)
            )
            if isinstance(res, dict) and res.get("Status") == 200:
                logger.info(f"✅ [BREEZE GTT CANCELLED] GTT_ID: {gtt_order_id}")
                return {"status": "success", "gtt_order_id": gtt_order_id}
            else:
                # Try three-leg cancel fallback in case it was created via three-leg endpoint
                res3 = self.client.gtt_three_leg_cancel_order(
                    exchange_code=exchange_code,
                    gtt_order_id=str(gtt_order_id)
                )
                if isinstance(res3, dict) and res3.get("Status") == 200:
                    logger.info(f"✅ [BREEZE GTT THREE-LEG CANCELLED] GTT_ID: {gtt_order_id}")
                    return {"status": "success", "gtt_order_id": gtt_order_id}
                err = str(res.get("Error") or res.get("message") or res)
                logger.warning(f"⚠️ [BREEZE GTT CANCEL WARNING] {err}")
                return {"status": "error", "message": err, "raw": res}
        except Exception as exc:
            logger.warning(f"⚠️ [BREEZE GTT CANCEL EXCEPTION] {exc}")
            return {"status": "error", "message": str(exc)}

    def place_gtt_bracket(
        self,
        contract: str,
        quantity: int,
        entry_price: float,
        sl_price: float,
        expected_target: float,
        max_target_boundary: float = BREEZE_GTT_MAX_TARGET_BOUNDARY,
        exchange_code: Optional[str] = None,
        expiry_iso: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Places dual single-leg GTT orders (Stoploss & initial bounded Target) on Breeze.
        Respects broker operating boundaries to avoid out-of-range rejections.
        Enables dynamic trailing modification via modify_trailing_gtt.
        """
        from trading_engine.adapters.symbol_translator import to_breeze_params
        bparams = to_breeze_params(contract, exact_expiry_iso=expiry_iso)
        if not bparams:
            return {"status": "error", "message": f"Cannot resolve Breeze params for {contract}"}

        exch = exchange_code or bparams.get("exchange_code", "NFO")
        stk = bparams.get("stock_code", "")
        prod = bparams.get("product_type", "options")
        right = bparams.get("right", "")
        strike = bparams.get("strike_price", "")
        exp_date = bparams.get("expiry_date", "")
        idx_or_stock = "index" if exch in ("NFO", "BFO") and stk in ("NIFTY", "CNXBAN", "BSESEN") else "stock"

        entry_px = float(entry_price)
        tick = BREEZE_GTT_TICK_SIZE
        sl_px = round(round(float(sl_price) / tick) * tick, 2)
        exp_tgt_px = round(round(float(expected_target) / tick) * tick, 2)

        # Calculate initial bounded target within broker operating band
        max_boundary = float(max_target_boundary) if max_target_boundary and max_target_boundary > 0 else BREEZE_GTT_MAX_TARGET_BOUNDARY
        initial_tgt = round(round(min(exp_tgt_px, entry_px + max_boundary) / tick) * tick, 2)

        logger.info(
            f"🛡️ [BREEZE GTT BRACKET INIT] Contract={contract} | Qty={quantity} | Entry=₹{entry_px:.2f} | "
            f"SL=₹{sl_px:.2f} | Initial Target=₹{initial_tgt:.2f} (Boundary +{max_boundary} pts) | Expected Target=₹{exp_tgt_px:.2f}"
        )

        # 1. Place Stop Loss Leg
        res_sl = self.place_gtt_order(
            stock_code=stk,
            exchange_code=exch,
            product=prod,
            quantity=quantity,
            expiry_date=exp_date,
            right=right,
            strike_price=strike,
            trigger_price=sl_px,
            leg_type="Stoploss",
            action="Sell",
            index_or_stock=idx_or_stock
        )
        gtt_sl_id = res_sl.get("gtt_order_id") if res_sl.get("status") == "success" else None

        # 2. Place Initial Target Leg
        res_tgt = self.place_gtt_order(
            stock_code=stk,
            exchange_code=exch,
            product=prod,
            quantity=quantity,
            expiry_date=exp_date,
            right=right,
            strike_price=strike,
            trigger_price=initial_tgt,
            leg_type="Target",
            action="Sell",
            index_or_stock=idx_or_stock
        )
        gtt_tgt_id = res_tgt.get("gtt_order_id") if res_tgt.get("status") == "success" else None

        return {
            "status": "success" if (gtt_sl_id or gtt_tgt_id) else "error",
            "gtt_sl_id": gtt_sl_id,
            "gtt_tgt_id": gtt_tgt_id,
            "initial_sl": sl_px,
            "initial_target": initial_tgt,
            "expected_target": exp_tgt_px,
            "max_target_boundary": max_boundary,
            "exchange_code": exch,
            "res_sl": res_sl,
            "res_tgt": res_tgt
        }

    def modify_trailing_gtt(
        self,
        exchange_code: str,
        gtt_sl_id: Optional[str] = None,
        new_sl: Optional[float] = None,
        gtt_tgt_id: Optional[str] = None,
        new_tgt: Optional[float] = None
    ) -> Dict[str, Any]:
        """
        Modifies both Stop Loss and Target legs of a trailing GTT order on Breeze.
        """
        results = {}
        if gtt_sl_id and new_sl is not None:
            results["sl"] = self.modify_gtt_order(
                exchange_code=exchange_code,
                gtt_order_id=gtt_sl_id,
                trigger_price=new_sl,
                leg_type="Stoploss"
            )
        if gtt_tgt_id and new_tgt is not None:
            results["target"] = self.modify_gtt_order(
                exchange_code=exchange_code,
                gtt_order_id=gtt_tgt_id,
                trigger_price=new_tgt,
                leg_type="Target"
            )
        return results

    def cancel_gtt_bracket(
        self,
        exchange_code: str,
        gtt_sl_id: Optional[str] = None,
        gtt_tgt_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Cancels active GTT bracket legs upon trade closure or manual square-off.
        """
        res = {}
        if gtt_sl_id:
            res["sl"] = self.cancel_gtt_order(exchange_code=exchange_code, gtt_order_id=gtt_sl_id)
        if gtt_tgt_id:
            res["target"] = self.cancel_gtt_order(exchange_code=exchange_code, gtt_order_id=gtt_tgt_id)
        return res

    def reset(self):
        """Resets cached client instance for hot-reload on credential update."""
        global _breeze_client
        if _breeze_client and hasattr(_breeze_client, "ws_disconnect"):
            try:
                _breeze_client.ws_disconnect()
            except Exception:
                pass
        _breeze_client = None
        self.client = None
        self.is_connected = False
        self.ws_connected = False
        self._subscribed_symbols.clear()
        self._token_to_symbol.clear()
        self._symbol_to_tokens.clear()



default_breeze_adapter = BreezeBrokerAdapter()
BreezeAdapter = BreezeBrokerAdapter
