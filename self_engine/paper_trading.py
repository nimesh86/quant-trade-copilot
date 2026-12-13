"""Broker-free paper trading for self_engine, driven by the VPS market feed."""

from __future__ import annotations

import json
import threading
from datetime import datetime, date
from pathlib import Path
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

from self_engine.live_paper import LiveMetaModel

IST = ZoneInfo("Asia/Kolkata")
STATE_PATH = Path(__file__).resolve().parent / "cache" / "paper_trading_state.json"
LOT_SIZE = 65


def _now() -> datetime:
    return datetime.now(IST)


def _default_state() -> Dict[str, Any]:
    return {
        "config": {
            "enabled": False,
            "model": "meta_catboost_NIFTY_t40_s40_h375.cbm",
            "trade_mode": "option",
            "feed_url": "wss://kesarisoft.com/ws?consumer=self_engine",
            "probability": 0.48,
            "target_points": 40.0,
            "stop_points": 40.0,
            "cooldown_bars": 5,
            "lots": 1,
            "brokerage_per_order": 20.0,
            "stt_sell_rate": 0.0015,
            "exchange_rate": 0.0003553,
            "sebi_rate": 0.000001,
            "stamp_buy_rate": 0.00003,
            "gst_rate": 0.18,
        },
        "fund_balance": 20000.0,
        "fund_ledger": [],
        "trades": [],
        "position": None,
        "last_exit_time": None,
        "last_signal": {"status": "disconnected", "direction": None},
        "feed_status": {"status": "disconnected"},
    }


class PaperTradingService:
    """Stateful self_engine paper account. It never imports or calls broker APIs."""

    def __init__(self, state_path: Optional[Path] = STATE_PATH, initial_config: Optional[Dict[str, Any]] = None,
                 initial_funds: Optional[float] = None) -> None:
        self._lock = threading.RLock()
        self._state = _default_state()
        self._state_path = Path(state_path) if state_path is not None else None
        if initial_config:
            self._state["config"].update(initial_config)
        if initial_funds is not None:
            self._state["fund_balance"] = float(initial_funds)
        self._runner: Optional[LiveMetaModel] = None
        self._warm_bars = []
        self._feed_bars = []
        self._forming_bar = None
        self._last_scored_bar = None
        self._last_closed_bar = None
        self._option_quotes: Dict[str, Dict[str, Any]] = {}
        if self._state_path is not None:
            self._load()

    def _load(self) -> None:
        if self._state_path is None or not self._state_path.exists():
            return
        try:
            saved = json.loads(self._state_path.read_text())
            defaults = _default_state()
            defaults.update(saved)
            defaults["config"] = {**_default_state()["config"], **saved.get("config", {})}
            defaults["fund_ledger"] = saved.get("fund_ledger", [])
            defaults["trades"] = saved.get("trades", [])
            self._state = defaults
        except Exception:
            # Keep the original file for inspection; start a clean in-memory state.
            self._state = _default_state()

    def _save(self) -> None:
        if self._state_path is None:
            return
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state, indent=2, default=str))
        tmp.replace(self._state_path)

    def config(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._state["config"])

    def update_config(self, values: Dict[str, Any]) -> Dict[str, Any]:
        allowed = set(_default_state()["config"])
        clean = {k: v for k, v in values.items() if k in allowed}
        if "trade_mode" in clean:
            clean["trade_mode"] = str(clean["trade_mode"]).lower()
            if clean["trade_mode"] not in ("option", "spot"):
                raise ValueError("trade_mode must be option or spot")
        if "model" in clean:
            from self_engine.live_paper import list_meta_models
            if str(clean["model"]) not in {m["filename"] for m in list_meta_models()}:
                raise ValueError("Select a CatBoost meta model available in self_engine/artifacts")
        if "feed_url" in clean:
            clean["feed_url"] = str(clean["feed_url"]).strip()
            if not clean["feed_url"].startswith(("ws://", "wss://")):
                raise ValueError("Feed URL must start with ws:// or wss://")
        for key in ("probability",):
            if key in clean and not 0.01 <= float(clean[key]) <= 0.99:
                raise ValueError(f"{key} must be between 0.01 and 0.99")
        for key in ("target_points", "stop_points", "lots"):
            if key in clean and float(clean[key]) <= 0:
                raise ValueError(f"{key} must be greater than zero")
        for key in ("cooldown_bars", "brokerage_per_order", "stt_sell_rate", "exchange_rate", "sebi_rate", "stamp_buy_rate", "gst_rate"):
            if key in clean and float(clean[key]) < 0:
                raise ValueError(f"{key} cannot be negative")
        if "enabled" in clean:
            clean["enabled"] = bool(clean["enabled"])
        for key in ("cooldown_bars", "lots"):
            if key in clean and int(float(clean[key])) != float(clean[key]):
                raise ValueError(f"{key} must be a whole number")
        with self._lock:
            self._state["config"].update(clean)
            self._save()
            return dict(self._state["config"])

    def set_feed_status(self, status: Dict[str, Any]) -> None:
        with self._lock:
            self._state["feed_status"] = dict(status)
            self._save()

    def add_funds(self, action: str, amount: float, note: str = "") -> Dict[str, Any]:
        amt = float(amount)
        if amt <= 0:
            raise ValueError("Amount must be greater than zero")
        action = action.upper()
        if action not in ("DEPOSIT", "WITHDRAW"):
            raise ValueError("Action must be DEPOSIT or WITHDRAW")
        with self._lock:
            balance = float(self._state["fund_balance"])
            if action == "WITHDRAW" and amt > self.available_funds():
                raise ValueError("Withdrawal exceeds available paper funds")
            balance += amt if action == "DEPOSIT" else -amt
            self._state["fund_balance"] = round(balance, 2)
            self._state["fund_ledger"].append({
                "time": _now().isoformat(), "action": action, "amount": round(amt, 2),
                "balance": self._state["fund_balance"], "note": note,
            })
            self._save()
            return self.funds()

    def available_funds(self) -> float:
        balance = float(self._state["fund_balance"])
        pos = self._state.get("position")
        reserve = float(pos.get("reserved_capital", 0.0)) if pos else 0.0
        return max(0.0, balance - reserve)

    def funds(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "balance": round(float(self._state["fund_balance"]), 2),
                "available": round(self.available_funds(), 2),
                "ledger": list(reversed(self._state["fund_ledger"][-100:])),
            }

    @staticmethod
    def _quote(row: Dict[str, Any], side: str) -> Dict[str, Any]:
        prefix = "call" if side == "CALL" else "put"
        return {
            "contract": row.get(f"{prefix}_contract") or row.get(f"{prefix}_symbol"),
            "strike": float(row.get("strike") or 0),
            "expiry": row.get("expiry"),
            "ltp": float(row.get(f"{prefix}_ltp") or 0),
            "source": str(row.get(f"{prefix}_source") or "UNKNOWN"),
            "timestamp": row.get(f"{prefix}_quote_timestamp") or row.get("quote_timestamp"),
            "delta": float(row.get(f"{prefix}_delta") or (0.5 if side == "CALL" else -0.5)),
        }

    def on_packet(self, packet: Dict[str, Any]) -> Dict[str, Any]:
        if packet.get("type") == "CONTRACT_TICK":
            with self._lock:
                pos = self._state.get("position")
                if pos and pos.get("mode") == "option" and str(packet.get("symbol") or "").upper() == str(pos.get("contract") or "").upper():
                    q = {"ltp": float(packet.get("ltp") or 0), "source": "VPS_ACTIVE_CONTRACT"}
                    self._option_quotes[f"{float(pos['strike']):.2f}:{pos['side']}"] = {
                        **q, "strike": float(pos["strike"]), "contract": pos["contract"], "timestamp": packet.get("timestamp"),
                    }
                    self._mark_position(float(packet.get("spot") or self._state.get("last_spot") or 0),
                                        packet.get("timestamp") or _now().isoformat(),
                                        self._option_quotes)
                return self.state()
        if packet.get("type") not in ("TICK_UPDATE", "LIVE_TICK", "BAR", "CANDLE"):
            return self.state()
        spot = float(packet.get("spot") or 0)
        ts = packet.get("timestamp") or _now().isoformat()
        chain = packet.get("option_chain") or {}
        rows = chain.get("chain") or []
        atm = chain.get("atm_strike")
        quotes: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            strike = float(row.get("strike") or 0)
            for side in ("CALL", "PUT"):
                q = self._quote(row, side)
                if q["ltp"] > 0:
                    quotes[f"{strike:.2f}:{side}"] = q

        with self._lock:
            active_quote = packet.get("active_option_quote") or {}
            pos = self._state.get("position")
            if (pos and pos.get("mode") == "option"
                    and str(active_quote.get("contract") or "").upper() == str(pos.get("contract") or "").upper()
                    and float(active_quote.get("ltp") or 0) > 0):
                quotes[f"{float(pos['strike']):.2f}:{pos['side']}"] = {
                    "contract": pos["contract"], "strike": float(pos["strike"]),
                    "ltp": float(active_quote["ltp"]),
                    "source": str(active_quote.get("source") or "UNKNOWN"),
                    "timestamp": active_quote.get("timestamp"), "delta": pos.get("delta", 0.5),
                }
            self._option_quotes = quotes
            if spot > 0:
                self._state["last_spot"] = spot
            self._state["atm_strike"] = float(atm or 0)
            self._mark_position(spot, ts, quotes)
            self._try_pending_entry(spot, chain, atm, ts)

            raw_bar = packet.get("forming_candle") or packet.get("candle") or packet.get("bar")
            if raw_bar:
                bar = self._clean_bar(raw_bar)
            elif spot > 0 and packet.get("type") != "TICK_UPDATE":
                bar = self._tick_bar(spot, ts)
            else:
                bar = None
            if bar:
                if self._forming_bar is None:
                    self._forming_bar = bar
                elif bar["timestamp"] > self._forming_bar["timestamp"]:
                    closed = self._forming_bar
                    self._forming_bar = bar
                    if closed["timestamp"] != self._last_scored_bar:
                        self._last_scored_bar = closed["timestamp"]
                        self._score_closed_bar(closed, spot, ts, chain, atm)
                        self._save()
                elif bar["timestamp"] == self._forming_bar["timestamp"]:
                    self._forming_bar = bar
            return self.state()

    @staticmethod
    def _clean_bar(bar: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            raw_ts = bar.get("timestamp") or bar.get("time")
            if isinstance(raw_ts, (int, float)) or str(raw_ts).isdigit():
                value = float(raw_ts)
                if value > 10_000_000_000:
                    value /= 1000.0
                ts_dt = datetime.fromtimestamp(value, IST).replace(tzinfo=None)
            else:
                ts_dt = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
                if ts_dt.tzinfo:
                    ts_dt = ts_dt.astimezone(IST).replace(tzinfo=None)
                else:
                    ts_dt = ts_dt.replace(tzinfo=IST).replace(tzinfo=None)
            ts = ts_dt.isoformat()
            out = {"timestamp": ts}
            for key in ("open", "high", "low", "close"):
                out[key] = float(bar[key])
            out["volume"] = float(bar.get("volume") or 0)
            return out if min(out[k] for k in ("open", "high", "low", "close")) > 0 else None
        except Exception:
            return None

    def _tick_bar(self, spot: float, ts: str) -> Dict[str, Any]:
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            dt = dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)
            dt = dt.replace(second=0, microsecond=0, tzinfo=None)
        except Exception:
            dt = _now().replace(second=0, microsecond=0, tzinfo=None)
        key = dt.isoformat()
        old = self._forming_bar
        if old and old["timestamp"] == key:
            old["high"] = max(old["high"], spot)
            old["low"] = min(old["low"], spot)
            old["close"] = spot
            return dict(old)
        return {"timestamp": key, "open": spot, "high": spot, "low": spot, "close": spot, "volume": 0}

    def _score_closed_bar(self, closed: Dict[str, Any], spot: float, packet_ts: str, chain: Dict[str, Any], atm: Any) -> None:
        self._last_closed_bar = dict(closed)
        self._feed_bars.append(closed)
        self._feed_bars = self._feed_bars[-500:]
        bars = [b for b in self._warm_bars if b["timestamp"] < self._feed_bars[0]["timestamp"]]
        bars.extend(self._feed_bars)
        cfg = self._state["config"]
        try:
            if self._runner is None:
                self._runner = LiveMetaModel()
            signal = self._runner.score_latest(bars, cfg["model"])
        except Exception as exc:
            signal = {"status": "error", "message": str(exc), "direction": None}
        signal.update({"model": cfg["model"], "trade_mode": cfg["trade_mode"], "feed_timestamp": packet_ts})
        self._state["last_signal"] = signal
        if not cfg["enabled"] or signal.get("direction") not in ("CALL", "PUT"):
            return
        if float(signal.get("probability") or 0) < float(cfg["probability"]):
            signal.update({"status": "below_threshold", "threshold": cfg["probability"]})
            return
        if self._state.get("position"):
            signal.update({"status": "position_open"})
            return
        now = datetime.fromisoformat(str(packet_ts).replace("Z", "+00:00"))
        if now.tzinfo:
            now = now.astimezone(IST)
        else:
            now = now.replace(tzinfo=IST)
        last_exit = self._state.get("last_exit_time")
        if last_exit:
            try:
                prev = datetime.fromisoformat(last_exit)
                if (now - prev).total_seconds() < int(cfg["cooldown_bars"]) * 60:
                    signal.update({"status": "cooldown"})
                    return
            except Exception:
                pass
        self._open_position(signal, closed, spot, chain, atm, now)

    def _open_position(self, signal: Dict[str, Any], candle: Dict[str, Any], spot: float, chain: Dict[str, Any], atm: Any, now: datetime) -> None:
        cfg = self._state["config"]
        mode = cfg["trade_mode"]
        side = signal["direction"]
        qty = max(1, int(cfg["lots"])) * LOT_SIZE
        entry = float(spot or signal.get("spot") or candle["close"])
        strike = float(atm or 0)
        contract = None
        delta = 0.5 if side == "CALL" else -0.5
        source = "NIFTY_SPOT_FEED"
        if mode == "option":
            row = next((r for r in chain.get("chain", []) if bool(r.get("is_atm")) or float(r.get("strike") or 0) == strike), None)
            if not row or strike <= 0:
                signal.update({"status": "waiting_atm_option_quote", "message": "Waiting for the VPS ATM option quote"})
                return
            quote = self._quote(row, side)
            source = quote["source"]
            if not self._usable_option_quote(quote, now):
                signal.update({"status": "waiting_real_option_quote", "message": "ATM option price is missing or theoretical"})
                return
            entry, contract, strike, delta = quote["ltp"], quote["contract"], quote["strike"], quote["delta"]
            if not contract:
                contract = f"NIFTY {chain.get('expiry') or ''} {int(strike)} {'CE' if side == 'CALL' else 'PE'}".strip()
        reserved = entry * qty if mode == "option" else 0.0
        if reserved > self.available_funds():
            signal.update({"status": "insufficient_funds", "required": round(reserved, 2)})
            return
        self._state["position"] = {
            "entry_time": now.isoformat(), "side": side, "mode": mode,
            "entry_price": round(entry, 2), "current_price": round(entry, 2),
            "entry_spot": round(float(spot or candle["close"]), 2), "current_spot": round(float(spot or candle["close"]), 2),
            "contract": contract or f"NIFTY SPOT {side}", "strike": strike, "expiry": chain.get("expiry"),
            "source": source, "delta": delta, "quantity": qty, "lots": max(1, int(cfg["lots"])),
            "probability": float(signal.get("probability") or 0), "setup": signal.get("setup"),
            "target": round(entry + float(cfg["target_points"]), 2) if mode == "option" else round(float(spot) + (1 if side == "CALL" else -1) * float(cfg["target_points"]), 2),
            "stop": round(max(0.05, entry - float(cfg["stop_points"])), 2) if mode == "option" else round(float(spot) - (1 if side == "CALL" else -1) * float(cfg["stop_points"]), 2),
            "target_points": float(cfg["target_points"]), "stop_points": float(cfg["stop_points"]),
            "reserved_capital": round(reserved, 2), "opened_candle": candle["timestamp"],
        }
        signal.update({"status": "entered", "contract": self._state["position"]["contract"]})
        self._save()

    def _mark_position(self, spot: float, timestamp: str, quotes: Dict[str, Dict[str, Any]]) -> None:
        pos = self._state.get("position")
        if not pos:
            return
        cfg = self._state["config"]
        if spot > 0:
            pos["current_spot"] = round(spot, 2)
        if pos["mode"] == "spot":
            px = spot
            signed = (spot - pos["entry_spot"]) * (1 if pos["side"] == "CALL" else -1)
            hit_target = signed >= float(pos.get("target_points", cfg["target_points"]))
            hit_stop = signed <= -float(pos.get("stop_points", cfg["stop_points"]))
            pnl_points = signed
        else:
            q = quotes.get(f"{float(pos['strike']):.2f}:{pos['side']}")
            if not q or not self._usable_option_quote(q, timestamp):
                return
            px = q["ltp"]
            pos["current_price"] = round(px, 2)
            pnl_points = px - float(pos["entry_price"])
            hit_target = pnl_points >= float(pos.get("target_points", cfg["target_points"]))
            hit_stop = pnl_points <= -float(pos.get("stop_points", cfg["stop_points"]))
        if pos["mode"] == "spot":
            pos["current_price"] = round(px, 2)
        pos["unrealized_points"] = round(pnl_points, 2)
        pos["unrealized_pnl"] = round(pnl_points * int(pos["quantity"]), 2)
        if hit_target or hit_stop:
            self._close_position(px, timestamp, "TARGET" if hit_target else "STOP")

    @staticmethod
    def _usable_option_quote(quote: Dict[str, Any], now_value: Any) -> bool:
        source = str(quote.get("source") or "").upper()
        if quote.get("ltp", 0) <= 0 or "THEORETICAL" in source or source in ("", "UNKNOWN"):
            return False
        raw_ts = quote.get("timestamp")
        if not raw_ts:
            return False
        try:
            if isinstance(raw_ts, (int, float)) or str(raw_ts).isdigit():
                epoch = float(raw_ts)
                if epoch > 10_000_000_000:
                    epoch /= 1000.0
                quote_ts = datetime.fromtimestamp(epoch, IST)
            else:
                quote_ts = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
            now = datetime.fromisoformat(str(now_value).replace("Z", "+00:00")) if not isinstance(now_value, datetime) else now_value
            quote_ts = quote_ts.replace(tzinfo=IST) if quote_ts.tzinfo is None else quote_ts.astimezone(IST)
            now = now.replace(tzinfo=IST) if now.tzinfo is None else now.astimezone(IST)
            age = (now - quote_ts).total_seconds()
            return -2.0 <= age <= 15.0
        except Exception:
            return False

    def _try_pending_entry(self, spot: float, chain: Dict[str, Any], atm: Any, timestamp: str) -> None:
        signal = self._state.get("last_signal") or {}
        if (not self._state["config"].get("enabled") or self._state.get("position")
                or signal.get("status") not in ("waiting_atm_option_quote", "waiting_real_option_quote")
                or signal.get("direction") not in ("CALL", "PUT") or not self._last_closed_bar):
            return
        try:
            now = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
            now = now.replace(tzinfo=IST) if now.tzinfo is None else now.astimezone(IST)
            signal_ts = datetime.fromisoformat(str(self._last_closed_bar["timestamp"]))
            signal_ts = signal_ts.replace(tzinfo=IST) if signal_ts.tzinfo is None else signal_ts.astimezone(IST)
            if (now - signal_ts).total_seconds() > 90:
                return
        except Exception:
            return
        self._open_position(signal, self._last_closed_bar, spot, chain, atm, now)

    def _charges(self, entry: float, exit_price: float, qty: int) -> float:
        cfg = self._state["config"]
        buy, sell = entry * qty, exit_price * qty
        brokerage = 2 * float(cfg["brokerage_per_order"])
        stt = sell * float(cfg["stt_sell_rate"])
        exchange = (buy + sell) * float(cfg["exchange_rate"])
        sebi = (buy + sell) * float(cfg["sebi_rate"])
        stamp = buy * float(cfg["stamp_buy_rate"])
        gst = (brokerage + exchange + sebi) * float(cfg["gst_rate"])
        return brokerage + stt + exchange + sebi + stamp + gst

    def _close_position(self, exit_price: float, timestamp: str, reason: str) -> None:
        pos = self._state.get("position")
        if not pos:
            return
        if pos["mode"] == "spot":
            points = (float(exit_price) - pos["entry_spot"]) * (1 if pos["side"] == "CALL" else -1)
            charges = 0.0
        else:
            points = float(exit_price) - float(pos["entry_price"])
            charges = self._charges(float(pos["entry_price"]), float(exit_price), int(pos["quantity"]))
        gross = points * int(pos["quantity"])
        net = gross - charges
        trade = {**pos, "exit_time": timestamp, "exit_price": round(float(exit_price), 2),
                 "points": round(points, 2), "gross_pnl": round(gross, 2),
                 "charges": round(charges, 2), "net_pnl": round(net, 2),
                 "exit_reason": reason, "is_win": net > 0}
        self._state["trades"].append(trade)
        self._state["fund_balance"] = round(float(self._state["fund_balance"]) + net, 2)
        self._state["last_exit_time"] = timestamp
        self._state["position"] = None
        self._save()

    def set_warm_bars(self, bars) -> None:
        with self._lock:
            self._warm_bars = list(bars)

    def history_size(self) -> int:
        with self._lock:
            return len(self._warm_bars)

    def candles(self) -> list[Dict[str, Any]]:
        with self._lock:
            return list(self._warm_bars[-2000:]) + list(self._feed_bars)

    def state(self) -> Dict[str, Any]:
        with self._lock:
            today = _now().date().isoformat()
            trades = [t for t in self._state["trades"] if str(t.get("entry_time", "")).startswith(today)]
            pnl = sum(float(t.get("net_pnl", 0)) for t in trades)
            wins = sum(bool(t.get("is_win")) for t in trades)
            losses = len(trades) - wins
            win_gross = sum(max(0.0, float(t.get("net_pnl", 0))) for t in trades)
            loss_gross = abs(sum(min(0.0, float(t.get("net_pnl", 0))) for t in trades))
            return {
                "config": dict(self._state["config"]), "funds": self.funds(),
                "spot": self._state.get("last_spot", 0),
                "atm_strike": self._state.get("atm_strike", 0),
                "signal": dict(self._state["last_signal"]), "feed_status": dict(self._state["feed_status"]),
                "position": dict(self._state["position"]) if self._state.get("position") else None,
                "today": {"trades": len(trades), "pnl": round(pnl, 2), "charges": round(sum(float(t.get("charges", 0)) for t in trades), 2),
                          "points": round(sum(float(t.get("points", 0)) for t in trades), 2), "wins": wins, "losses": losses,
                          "win_rate": round(wins / len(trades) * 100, 2) if trades else 0.0,
                          "profit_factor": round(win_gross / loss_gross, 2) if loss_gross else ("Infinity" if win_gross else 0)},
                "trades": list(reversed(trades)),
                "atm_quotes": dict(self._option_quotes),
            }

    def trades(self, trade_date: Optional[str] = None) -> list[Dict[str, Any]]:
        with self._lock:
            trades = self._state["trades"]
            if trade_date:
                trades = [t for t in trades if str(t.get("entry_time", "")).startswith(trade_date)
                          or str(t.get("exit_time", "")).startswith(trade_date)]
            return list(reversed(trades))

    def calendar(self, year: int, month: int) -> Dict[str, Any]:
        with self._lock:
            prefix = f"{year:04d}-{month:02d}-"
            days: Dict[str, Dict[str, Any]] = {}
            for t in self._state["trades"]:
                d = str(t.get("entry_time", ""))[:10]
                if d.startswith(prefix):
                    row = days.setdefault(d, {"trades": 0, "pnl": 0.0})
                    row["trades"] += 1
                    row["pnl"] += float(t.get("net_pnl", 0))
            for v in days.values():
                v["pnl"] = round(v["pnl"], 2)
            return {"year": year, "month": month, "days": days, "trades": list(reversed(self._state["trades"]))}


paper_trader = PaperTradingService()
