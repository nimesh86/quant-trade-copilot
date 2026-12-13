"""Isolated, deterministic historical replay through the live paper strategy service."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any, Dict, Optional

import pandas as pd

from self_engine.dbws import load_dbws_packets, pace_seconds
from self_engine.paper_trading import PaperTradingService, paper_trader


class PaperSimulationManager:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self._service: Optional[PaperTradingService] = None
        self._meta: Dict[str, Any] = {"status": "idle"}
        self._error: Optional[str] = None

    async def start(self, trade_date: str, start_time: str, end_time: str, speed: float,
                    overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        async with self._lock:
            if self._task and not self._task.done():
                raise ValueError("A paper simulation is already running")
            try:
                datetime.strptime(trade_date, "%Y-%m-%d")
                datetime.strptime(start_time, "%H:%M")
                datetime.strptime(end_time, "%H:%M")
                if start_time >= end_time:
                    raise ValueError("End time must be later than start time")
                delay = pace_seconds(float(speed))
            except (TypeError, ValueError) as exc:
                raise ValueError(str(exc)) from exc
            config = paper_trader.config()
            self._service = PaperTradingService(state_path=None, initial_config=config,
                                                initial_funds=paper_trader.funds()["balance"])
            safe_overrides = dict(overrides or {})
            safe_overrides["enabled"] = True
            self._service.update_config(safe_overrides)
            self._stop = asyncio.Event()
            self._error = None
            self._meta = {"status": "loading", "date": trade_date, "start_time": start_time,
                          "end_time": end_time, "speed": float(speed), "processed": 0, "total": 0}
            self._task = asyncio.create_task(self._run(trade_date, start_time, end_time, delay))
            return self.status()

    async def _run(self, trade_date: str, start_time: str, end_time: str, delay: float) -> None:
        service = self._service
        assert service is not None
        try:
            from self_engine.data_loader import load_spot_candles_till
            start_ts = pd.Timestamp(f"{trade_date} {start_time}")
            history = await asyncio.to_thread(load_spot_candles_till, "NIFTY", trade_date, 1200)
            warm = [{"timestamp": pd.Timestamp(r.timestamp).isoformat(), "open": float(r.open),
                     "high": float(r.high), "low": float(r.low), "close": float(r.close),
                     "volume": float(r.volume or 0)} for r in history.itertuples(index=False)
                    if pd.Timestamp(r.timestamp) < start_ts]
            service.set_warm_bars(warm)
            packets, _ = await asyncio.to_thread(load_dbws_packets, trade_date, start_time, end_time)
            self._meta.update({"status": "running", "total": len(packets), "warmed_candles": len(warm)})
            for index, packet in enumerate(packets, 1):
                if self._stop.is_set():
                    break
                await asyncio.to_thread(service.on_packet, packet)
                self._meta["processed"] = index
                if delay:
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=delay)
                    except asyncio.TimeoutError:
                        pass
            self._meta["status"] = "stopped" if self._stop.is_set() else "complete"
        except asyncio.CancelledError:
            self._meta["status"] = "stopped"
            raise
        except Exception as exc:
            self._error = str(exc)
            self._meta["status"] = "error"

    async def stop(self) -> Dict[str, Any]:
        self._stop.set()
        if self._task and not self._task.done():
            await self._task
        return self.status()

    def status(self) -> Dict[str, Any]:
        meta = dict(self._meta)
        service = self._service
        if service is None:
            return {**meta, "error": self._error, "trades": [], "position": None}
        trades = service.trades(meta.get("date"))
        net_values = [float(t.get("net_pnl", 0)) for t in trades]
        wins = sum(x > 0 for x in net_values)
        profits = sum(x for x in net_values if x > 0)
        losses = -sum(x for x in net_values if x < 0)
        total = len(net_values)
        return {**meta, "error": self._error, "trades": trades,
                "position": service.state().get("position"), "state": service.state(),
                "candles": service.candles()[-2500:],
                "summary": {"trades": total, "pnl": round(sum(net_values), 2),
                            "charges": round(sum(float(t.get("charges", 0)) for t in trades), 2),
                            "wins": wins, "losses": total - wins,
                            "win_rate": round(wins / total * 100, 2) if total else 0,
                            "profit_factor": round(profits / losses, 2) if losses else ("Infinity" if profits else 0)}}


paper_simulation = PaperSimulationManager()
