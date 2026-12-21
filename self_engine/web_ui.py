"""Simple temporary FastAPI + TradingView Lightweight Charts UI for self_engine."""

from __future__ import annotations

import json
import re
import asyncio
from contextlib import asynccontextmanager
from datetime import date
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

import pandas as pd
import uvicorn
from fastapi import Body, FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from self_engine.engine import DEFAULT_ARTIFACTS_DIR, run_backtest

_paper_feed_task = None
_paper_history_task = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Start paper services without making the web server wait on TimescaleDB."""
    global _paper_feed_task, _paper_history_task
    from self_engine.paper_trading import paper_trader

    async def warm_history():
        try:
            from self_engine.data_loader import load_spot_candles_till
            till = datetime.now().strftime("%Y-%m-%d")
            df = await asyncio.to_thread(load_spot_candles_till, "NIFTY", till, 1200)
            bars = []
            for r in df.itertuples(index=False):
                bars.append({"timestamp": pd.Timestamp(r.timestamp).isoformat(), "open": float(r.open),
                             "high": float(r.high), "low": float(r.low), "close": float(r.close),
                             "volume": float(getattr(r, "volume", 0) or 0)})
            paper_trader.set_warm_bars(bars)
            return len(bars)
        except Exception as exc:
            paper_trader.set_feed_status({"status": "history_unavailable", "message": str(exc)})
            return 0

    async def retry_warm_history():
        while paper_trader.history_size() < 60:
            await warm_history()
            if paper_trader.history_size() < 60:
                await asyncio.sleep(60)

    async def consume_feed():
        import websockets
        while True:
            cfg = paper_trader.config()
            url = str(cfg.get("feed_url") or "").strip()
            try:
                if not url.startswith(("ws://", "wss://")):
                    raise ValueError("Configure a ws:// or wss:// VPS feed URL")
                async with websockets.connect(url, open_timeout=8, close_timeout=3,
                                              ping_interval=20, max_size=2_000_000) as ws:
                    paper_trader.set_feed_status({"status": "connected", "url": url,
                                                  "connected_at": datetime.now().astimezone().isoformat()})
                    subscribed_contract = None
                    while True:
                        if url != str(paper_trader.config().get("feed_url") or "").strip():
                            break
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=25)
                        except asyncio.TimeoutError:
                            await ws.send(json.dumps({"type": "PING"}))
                            continue
                        try:
                            packet = json.loads(raw)
                        except Exception:
                            continue
                        if packet.get("type") in ("TICK_UPDATE", "LIVE_TICK", "BAR", "CANDLE"):
                            await asyncio.to_thread(paper_trader.on_packet, packet)
                        elif packet.get("type") == "CONTRACT_TICK":
                            await asyncio.to_thread(paper_trader.on_packet, packet)
                        position = paper_trader.state().get("position") or {}
                        wanted_contract = position.get("contract") if position.get("mode") == "option" else None
                        if wanted_contract != subscribed_contract:
                            if subscribed_contract:
                                await ws.send(json.dumps({"type": "STOP_ACTIVE_OPTION", "contract": subscribed_contract}))
                            if wanted_contract:
                                await ws.send(json.dumps({"type": "REQUEST_ACTIVE_OPTION", "contract": wanted_contract}))
                            subscribed_contract = wanted_contract
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                paper_trader.set_feed_status({"status": "disconnected", "url": url,
                                              "message": str(exc), "updated_at": datetime.now().astimezone().isoformat()})
                await asyncio.sleep(3)

    _paper_history_task = asyncio.create_task(retry_warm_history())
    _paper_feed_task = asyncio.create_task(consume_feed())
    try:
        yield
    finally:
        for task in (_paper_feed_task, _paper_history_task):
            if task and not task.done():
                task.cancel()
        for task in (_paper_feed_task, _paper_history_task):
            if task:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        _paper_feed_task = None
        _paper_history_task = None


app = FastAPI(title="Self Engine Backtest UI", lifespan=lifespan)
SAVED_BACKTESTS_DIR = DEFAULT_ARTIFACTS_DIR / "saved_backtests"
PAPER_UI_PATH = Path(__file__).resolve().parent / "paper_ui.html"
TRAIN_UI_PATH = Path(__file__).resolve().parent / "train_ui.html"


@app.get("/api/paper/config")
def api_paper_config():
    from self_engine.paper_trading import paper_trader
    return paper_trader.config()


@app.post("/api/paper/config")
def api_paper_config_save(payload: Dict[str, Any] = Body(default={})):
    from self_engine.paper_trading import paper_trader
    try:
        return paper_trader.update_config(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/paper/models")
def api_paper_models():
    from self_engine.live_paper import list_meta_models
    return {"models": list_meta_models()}


@app.get("/api/paper/state")
def api_paper_state():
    from self_engine.paper_trading import paper_trader
    return paper_trader.state()


@app.get("/api/paper/funds")
def api_paper_funds(date: Optional[str] = Query(None)):
    from self_engine.paper_trading import paper_trader
    return paper_trader.funds(date)


@app.post("/api/paper/funds")
def api_paper_funds_update(payload: Dict[str, Any] = Body(...)):
    from self_engine.paper_trading import paper_trader
    try:
        return paper_trader.add_funds(payload.get("action", ""), payload.get("amount", 0), payload.get("note", ""))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/paper/trades")
def api_paper_trades(date: Optional[str] = Query(None)):
    from self_engine.paper_trading import paper_trader
    state = paper_trader.state()
    return {"trades": paper_trader.trades(date), "position": state["position"]}


@app.get("/api/paper/calendar")
def api_paper_calendar(year: int = Query(...), month: int = Query(...)):
    from self_engine.paper_trading import paper_trader
    return paper_trader.calendar(year, month)


@app.get("/api/paper/candles")
def api_paper_candles():
    from self_engine.paper_trading import paper_trader
    candles = []
    for b in paper_trader.candles():
        try:
            ts = pd.Timestamp(b["timestamp"])
            ts = ts.tz_localize("Asia/Kolkata") if ts.tzinfo is None else ts.tz_convert("Asia/Kolkata")
            candles.append({"time": _to_chart_ts(ts.tz_localize(None)), **{k: float(b[k]) for k in ("open", "high", "low", "close")}})
        except Exception:
            continue
    unique = {x["time"]: x for x in candles}
    state = paper_trader.state()
    return {"symbol": "NIFTY", "candles": [unique[k] for k in sorted(unique)][-2500:],
            "signal": state["signal"], "feed_status": state["feed_status"]}


@app.post("/api/paper/feed/test")
async def api_paper_feed_test():
    import websockets
    from self_engine.paper_trading import paper_trader
    url = str(paper_trader.config().get("feed_url") or "").strip()
    try:
        async with websockets.connect(url, open_timeout=5, close_timeout=2, ping_interval=None, max_size=2_000_000) as ws:
            packet = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
            return {"connected": True, "initial_packet": packet.get("type"), "url": url}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"VPS feed connection failed: {exc}") from exc


@app.get("/api/paper-simulation/state")
def api_paper_simulation_state():
    from self_engine.paper_simulation import paper_simulation
    return paper_simulation.status()


@app.post("/api/paper-simulation/start")
async def api_paper_simulation_start(payload: Dict[str, Any] = Body(...)):
    from self_engine.paper_simulation import paper_simulation
    try:
        raw_cap = payload.get("initial_capital")
        cap = float(raw_cap) if raw_cap not in (None, "") else None
        return await paper_simulation.start(
            str(payload.get("date", "")), str(payload.get("start_time", "09:15")),
            str(payload.get("end_time", "15:30")), float(payload.get("speed", 60)),
            payload.get("config") or {}, initial_capital=cap,
        )
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/paper-simulation/stop")
async def api_paper_simulation_stop():
    from self_engine.paper_simulation import paper_simulation
    return await paper_simulation.stop()


@app.get("/api/train/status")
def api_train_status():
    from self_engine.training_lab import training_lab
    return training_lab.status()


@app.get("/api/train/runs")
def api_train_runs():
    from self_engine.training_lab import training_lab
    return {"runs": training_lab.runs()}


@app.post("/api/train/start")
def api_train_start(payload: Dict[str, Any]):
    from self_engine.training_lab import training_lab
    try:
        return training_lab.start(payload or {})
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.post("/api/train/stop")
def api_train_stop():
    from self_engine.training_lab import training_lab
    return training_lab.stop()


@app.post("/api/train/evaluate")
def api_train_evaluate(payload: Dict[str, Any]):
    from self_engine.training_lab import evaluate_runs_with_gemini
    try:
        return evaluate_runs_with_gemini(
            run_ids=list(payload.get("run_ids") or []),
            api_key=payload.get("api_key"),
            gemini_model=str(payload.get("gemini_model") or "gemini-4-hydrogen"),
            extra_prompt=str(payload.get("extra_prompt") or ""),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/train/gemini-key/status")
def api_train_gemini_key_status():
    from self_engine.training_lab import gemini_key_status
    return gemini_key_status()


@app.post("/api/train/gemini-key")
def api_train_gemini_key_save(payload: Dict[str, Any]):
    from self_engine.training_lab import save_encrypted_gemini_key
    try:
        return save_encrypted_gemini_key(str((payload or {}).get("api_key") or ""))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/train/agent/status")
def api_train_agent_status():
    from self_engine.training_lab import training_agent
    return training_agent.status()


@app.post("/api/train/agent/start")
def api_train_agent_start(payload: Dict[str, Any]):
    from self_engine.training_lab import training_agent
    try:
        return training_agent.start(payload or {})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/train/agent/stop")
def api_train_agent_stop():
    from self_engine.training_lab import training_agent
    return training_agent.stop()


@app.post("/api/train/agent/decision")
def api_train_agent_decision(payload: Dict[str, Any]):
    from self_engine.training_lab import training_agent
    try:
        return training_agent.submit_decision(payload or {})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/train/filters")
def api_train_filters_get():
    from self_engine.training_lab import load_train_filters
    return {"filters": load_train_filters()}


@app.post("/api/train/filters")
def api_train_filters_save(payload: Dict[str, Any]):
    from self_engine.training_lab import save_train_filters
    return {"filters": save_train_filters((payload or {}).get("filters") or {})}


@app.post("/api/train/check-duplicates")
def api_train_check_duplicates(payload: Dict[str, Any]):
    from self_engine.training_lab import find_duplicate_runs
    dups = find_duplicate_runs(payload or {})
    return {"duplicates": dups, "has_duplicates": len(dups) > 0}


@app.post("/api/train/suggest-untested")
def api_train_suggest_untested(payload: Dict[str, Any]):
    from self_engine.training_lab import suggest_untested_with_gemini
    try:
        return suggest_untested_with_gemini(
            api_key=(payload or {}).get("api_key"),
            gemini_model=str((payload or {}).get("gemini_model") or "gemini-4-hydrogen"),
            extra_prompt=str((payload or {}).get("extra_prompt") or ""),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.websocket("/dbws")
async def dbws(
    websocket: WebSocket,
    date: str,
    start: str = "09:15",
    end: str = "15:30",
    speed: float = 60,
    include_futures: bool = True,
    include_depth: bool = True,
    include_option_ticks: bool = True,
):
    """Replay raw stored spot ticks, futures ticks, Best-5 market depth, and option quotes/Greeks in time chunks."""
    await websocket.accept()
    active_contract = {"symbol": None}
    control_task = None
    try:
        from self_engine.dbws import count_tick_replay, iter_live_replay_chunks
        if float(speed) <= 0:
            raise ValueError("Replay speed must be greater than zero")
        counts = await asyncio.to_thread(
            count_tick_replay,
            date,
            start,
            end,
            include_depth=include_depth,
            include_futures=include_futures,
            include_option_ticks=include_option_ticks,
        )
        total = counts["total"]
        has_option_bars = counts["option_bar_minutes"] > 0
        await websocket.send_json({
            "type": "DBWS_INIT", "date": date, "total": total,
            "spot_ticks": counts["spot_ticks"],
            "futures_ticks": counts.get("futures_ticks", 0),
            "depth_rows": counts.get("depth_rows", 0),
            "option_snapshots": counts["option_snapshots"],
            "option_quote_rows": counts["option_quote_rows"],
            "option_ticks": counts["option_ticks"],
            "option_bars": counts["option_bars"],
            "option_bar_minutes": counts["option_bar_minutes"],
            "speed": float(speed),
            "source": "spot + NIFTY-I futures + market_depth (Best-5) + option ticks + option_chain snapshots",
        })

        async def read_controls():
            while True:
                msg = await websocket.receive_json()
                action = str(msg.get("type") or "").upper()
                if action in ("SUBSCRIBE_ACTIVE_OPTION", "REQUEST_ACTIVE_OPTION"):
                    active_contract["symbol"] = str(msg.get("contract") or "").strip() or None
                elif action in ("UNSUBSCRIBE_ACTIVE_OPTION", "STOP_ACTIVE_OPTION"):
                    if not msg.get("contract") or active_contract["symbol"] == msg.get("contract"):
                        active_contract["symbol"] = None

        control_task = asyncio.create_task(read_controls())
        latest_spot = 0.0
        last_raw_volume = None
        current_minute = None
        forming = None
        sent = 0
        loop = asyncio.get_running_loop()
        first_ts = None
        wall_start = None

        async def send_event(packet, packet_ts):
            nonlocal first_ts, wall_start
            ts_val = pd.Timestamp(packet_ts)
            if first_ts is None:
                first_ts = ts_val
                wall_start = loop.time()
            target_wall = wall_start + (ts_val - first_ts).total_seconds() / (60.0 * float(speed))
            delay = target_wall - loop.time()
            if delay > 0.001:
                await asyncio.sleep(delay)
            elif sent % 200 == 0:
                await asyncio.sleep(0)
            await websocket.send_json(packet)

        def clean_num(value):
            if value is None or pd.isna(value):
                return None
            if hasattr(value, "item"):
                value = value.item()
            return value

        def quote_fields(row, stamp):
            return {
                "contract": str(row.symbol), "ltp": float(row.ltp),
                "bid_price": clean_num(row.bid_price), "ask_price": clean_num(row.ask_price),
                "volume": int(clean_num(row.volume) or 0), "oi": int(clean_num(row.oi) or 0),
                "oi_change": int(clean_num(row.oi_change) or 0), "iv": clean_num(row.iv),
                "delta": clean_num(row.delta), "gamma": clean_num(row.gamma),
                "theta": clean_num(row.theta), "vega": clean_num(row.vega),
                "strike": float(row.strike), "expiry": str(row.expiry),
                "option_type": str(row.option_type).upper(),
                "source": "HISTORICAL_OPTION_SNAPSHOT", "timestamp": stamp,
            }

        def quote_chain(rows, stamp, spot_price):
            if rows.empty:
                return {"underlying": "NIFTY", "spot": spot_price,
                        "atm_strike": float(round(spot_price / 50.0) * 50.0), "chain": []}
            # Resolve near-ATM strikes from spot only, like the backtest's ATM
            # resolver. Option price and Greeks are execution metadata only.
            atm_value = float(round(spot_price / 50.0) * 50.0)
            selectable = rows.copy()
            selectable["strike"] = pd.to_numeric(selectable.strike, errors="coerce")
            selectable["strike_distance"] = (selectable.strike - atm_value).abs()
            selectable = selectable[selectable.strike_distance <= 100.0]
            if selectable.empty:
                return {"underlying": "NIFTY", "spot": spot_price, "atm_strike": atm_value, "chain": []}
            nearest_expiry = str(selectable.sort_values(["expiry", "strike_distance"]).iloc[0].expiry)
            near_rows = (selectable[selectable["expiry"].astype(str) == nearest_expiry]
                         .sort_values(["strike_distance", "strike", "option_type"])
                         .drop_duplicates(["strike", "option_type"]))
            by_strike: Dict[float, Dict[str, Any]] = {}
            for row in near_rows.itertuples(index=False):
                st_val = float(row.strike)
                entry = by_strike.setdefault(st_val, {
                    "strike": st_val,
                    "is_atm": st_val == atm_value,
                    "expiry": nearest_expiry,
                })
                side = "call" if str(row.option_type).upper() in ("CE", "CALL") else "put"
                q = quote_fields(row, stamp)
                entry.update({
                    f"{side}_contract": q["contract"], f"{side}_ltp": q["ltp"],
                    f"{side}_source": q["source"], f"{side}_quote_timestamp": stamp,
                    f"{side}_bid_price": q["bid_price"], f"{side}_ask_price": q["ask_price"],
                    f"{side}_volume": q["volume"], f"{side}_oi": q["oi"],
                    f"{side}_oi_change": q["oi_change"], f"{side}_iv": q["iv"],
                    f"{side}_delta": q["delta"], f"{side}_gamma": q["gamma"],
                    f"{side}_theta": q["theta"], f"{side}_vega": q["vega"],
                })
            chain_list = list(by_strike.values())
            atm_strike = float(chain_list[0]["strike"]) if chain_list else atm_value
            return {"underlying": "NIFTY", "spot": spot_price,
                    "atm_strike": atm_strike, "expiry": nearest_expiry, "chain": chain_list}

        def clean_ts(value):
            if value is None or pd.isna(value):
                return None
            return pd.Timestamp(value).isoformat()

        chunk_iter = iter_live_replay_chunks(
            date,
            start,
            end,
            chunk_minutes=15,
            has_option_bars=has_option_bars,
            include_futures=include_futures,
            include_depth=include_depth,
            include_option_ticks=include_option_ticks,
        )
        while True:
            chunk = await asyncio.to_thread(next, chunk_iter, None)
            if chunk is None:
                break
            spot_ticks, futures_ticks, option_ticks, contract_ticks, option_bars, depth_rows = chunk
            option_groups = list(option_ticks.groupby("timestamp", sort=True)) if not option_ticks.empty else []
            option_bar_groups = list(option_bars.groupby("timestamp", sort=True)) if not option_bars.empty else []
            if option_bar_groups:
                option_groups = []

            spot_iter = iter(spot_ticks.itertuples(index=False))
            next_spot = next(spot_iter, None)
            futures_iter = iter(futures_ticks.itertuples(index=False)) if not futures_ticks.empty else iter(())
            next_futures = next(futures_iter, None)
            depth_iter = iter(depth_rows.itertuples(index=False)) if not depth_rows.empty else iter(())
            next_depth = next(depth_iter, None)
            option_iter = iter(option_groups)
            next_option = next(option_iter, None)
            option_bar_iter = iter(option_bar_groups)
            next_option_bar = next(option_bar_iter, None)
            contract_iter = iter(contract_ticks.itertuples(index=False))
            next_contract_tick = next(contract_iter, None)

            while (
                next_spot is not None
                or next_futures is not None
                or next_depth is not None
                or next_option is not None
                or next_contract_tick is not None
                or next_option_bar is not None
            ):
                candidates = []
                if next_spot is not None:
                    candidates.append((pd.Timestamp(next_spot.timestamp), 0, "spot"))
                if next_futures is not None:
                    candidates.append((pd.Timestamp(next_futures.timestamp), 1, "futures"))
                if next_depth is not None:
                    candidates.append((pd.Timestamp(next_depth.timestamp), 2, "depth"))
                if next_contract_tick is not None:
                    candidates.append((pd.Timestamp(next_contract_tick.timestamp), 3, "contract"))
                if next_option is not None:
                    candidates.append((pd.Timestamp(next_option[0]), 4, "option"))
                if next_option_bar is not None:
                    candidates.append((pd.Timestamp(next_option_bar[0]), 5, "option_bar"))
                _, _, kind = min(candidates, key=lambda x: (x[0], x[1]))

                if kind == "option_bar":
                    snapshot_ts, rows = next_option_bar
                    stamp = pd.Timestamp(snapshot_ts).isoformat()
                    option_rows = [{
                        "contract": str(row.symbol), "strike": float(row.strike),
                        "expiry": str(row.expiry), "option_type": str(row.option_type).upper(),
                        "open": float(row.open), "high": float(row.high),
                        "low": float(row.low), "ltp": float(row.close),
                        "volume": clean_num(row.volume), "oi": clean_num(row.oi),
                        "source": "HISTORICAL_OPTION_CANDLE", "timestamp": stamp,
                    } for row in rows.itertuples(index=False) if float(row.close) > 0]
                    packet = {"type": "OPTION_BAR_SNAPSHOT", "timestamp": stamp,
                              "spot": latest_spot, "option_bars": option_rows}
                    await send_event(packet, snapshot_ts)
                    next_option_bar = next(option_bar_iter, None)
                elif kind == "futures":
                    row = next_futures
                    ts = pd.Timestamp(row.timestamp)
                    stamp = ts.isoformat()
                    fut_px = float(row.price)
                    packet = {
                        "type": "FUTURES_TICK",
                        "timestamp": stamp,
                        "exchange_ts": clean_ts(getattr(row, "exchange_ts", None)),
                        "symbol": str(row.symbol),
                        "price": fut_px,
                        "spot": latest_spot,
                        "basis": round(fut_px - latest_spot, 2) if latest_spot > 0 else None,
                        "volume": clean_num(row.volume),
                        "ltq": clean_num(getattr(row, "ltq", None)),
                        "bid_price": clean_num(row.bid_price),
                        "ask_price": clean_num(row.ask_price),
                        "bid_qty": clean_num(row.bid_qty),
                        "ask_qty": clean_num(row.ask_qty),
                        "total_buy_qty": clean_num(getattr(row, "total_buy_qty", None)),
                        "total_sell_qty": clean_num(getattr(row, "total_sell_qty", None)),
                        "oi": clean_num(row.oi),
                        "prev_oi": clean_num(getattr(row, "prev_oi", None)),
                        "atp": clean_num(getattr(row, "atp", None)),
                        "turnover": clean_num(getattr(row, "turnover", None)),
                    }
                    await send_event(packet, ts)
                    next_futures = next(futures_iter, None)
                elif kind == "depth":
                    row = next_depth
                    ts = pd.Timestamp(row.timestamp)
                    stamp = ts.isoformat()
                    packet = {
                        "type": "MARKET_DEPTH",
                        "timestamp": stamp,
                        "exchange_ts": clean_ts(getattr(row, "exchange_ts", None)),
                        "symbol": str(row.symbol),
                        "source_broker": str(getattr(row, "source_broker", "") or "breeze"),
                        "ltp": clean_num(getattr(row, "ltp", None)),
                        "total_buy_qty": clean_num(getattr(row, "total_buy_qty", None)),
                        "total_sell_qty": clean_num(getattr(row, "total_sell_qty", None)),
                        "bids": row.bids if isinstance(row.bids, list) else [],
                        "asks": row.asks if isinstance(row.asks, list) else [],
                    }
                    await send_event(packet, ts)
                    next_depth = next(depth_iter, None)
                elif kind == "contract":
                    row = next_contract_tick
                    stamp = pd.Timestamp(row.timestamp).isoformat()
                    packet = {
                        "type": "CONTRACT_TICK", "timestamp": stamp,
                        "exchange_ts": clean_ts(getattr(row, "exchange_ts", None)),
                        "spot": latest_spot,
                        "symbol": str(row.symbol), "ltp": float(row.ltp),
                        "volume": clean_num(row.volume),
                        "ltq": clean_num(getattr(row, "ltq", None)),
                        "oi": clean_num(row.oi),
                        "prev_oi": clean_num(getattr(row, "prev_oi", None)),
                        "atp": clean_num(getattr(row, "atp", None)),
                        "turnover": clean_num(getattr(row, "turnover", None)),
                        "bid_price": clean_num(row.bid_price), "ask_price": clean_num(row.ask_price),
                        "bid_qty": clean_num(getattr(row, "bid_qty", None)),
                        "ask_qty": clean_num(getattr(row, "ask_qty", None)),
                        "total_buy_qty": clean_num(getattr(row, "total_buy_qty", None)),
                        "total_sell_qty": clean_num(getattr(row, "total_sell_qty", None)),
                        "iv": clean_num(row.iv), "delta": clean_num(row.delta),
                        "gamma": clean_num(row.gamma), "theta": clean_num(row.theta),
                        "vega": clean_num(row.vega), "oi_change": clean_num(row.oi_change),
                        "strike": clean_num(row.strike),
                        "expiry": str(row.expiry) if clean_num(row.expiry) else None,
                        "option_type": str(row.option_type).upper() if clean_num(row.option_type) else None,
                    }
                    await send_event(packet, row.timestamp)
                    next_contract_tick = next(contract_iter, None)
                elif kind == "option":
                    await asyncio.sleep(0)
                    snapshot_ts, rows = next_option
                    stamp = pd.Timestamp(snapshot_ts).isoformat()
                    chain = quote_chain(rows, stamp, latest_spot)
                    packet = {"type": "OPTION_SNAPSHOT", "timestamp": stamp,
                              "spot": latest_spot, "option_chain": chain}
                    contract = active_contract["symbol"]
                    if contract:
                        match = rows[rows.symbol.astype(str).str.upper() == contract.upper()]
                        if not match.empty:
                            packet["active_option_quote"] = quote_fields(next(match.itertuples(index=False)), stamp)
                    await send_event(packet, snapshot_ts)
                    next_option = next(option_iter, None)
                else:
                    row = next_spot
                    ts = pd.Timestamp(row.timestamp)
                    stamp = ts.isoformat()
                    latest_spot = float(row.price)
                    minute = ts.floor("min")
                    raw_volume = int(clean_num(getattr(row, "total_volume", None)) or clean_num(row.volume) or 0)
                    delta_volume = raw_volume if last_raw_volume is None or raw_volume < last_raw_volume else raw_volume - last_raw_volume
                    last_raw_volume = raw_volume
                    if current_minute != minute:
                        current_minute = minute
                        forming = {"timestamp": minute.isoformat(), "open": latest_spot,
                                   "high": latest_spot, "low": latest_spot, "close": latest_spot,
                                   "volume": int(delta_volume)}
                    else:
                        forming["high"] = max(forming["high"], latest_spot)
                        forming["low"] = min(forming["low"], latest_spot)
                        forming["close"] = latest_spot
                        forming["volume"] += int(delta_volume)
                    spot_quote = {name: clean_num(getattr(row, name, None)) for name in
                                  ("bid_price", "ask_price", "bid_qty", "ask_qty", "ltq",
                                   "total_buy_qty", "total_sell_qty", "oi", "atp",
                                   "total_volume", "prev_oi", "turnover")}
                    spot_quote["exchange_ts"] = clean_ts(getattr(row, "exchange_ts", None))
                    packet = {"type": "TICK_UPDATE", "timestamp": stamp,
                              "exchange_ts": spot_quote["exchange_ts"],
                              "spot": latest_spot,
                              "spot_quote": spot_quote, "forming_candle": dict(forming),
                              "option_chain": {"underlying": "NIFTY",
                                               "atm_strike": float(round(latest_spot / 50.0) * 50.0),
                                               "chain": []}}
                    await send_event(packet, ts)
                    next_spot = next(spot_iter, None)
                sent += 1
                if sent % 500 == 0:
                    await websocket.send_json({"type": "DBWS_PROGRESS", "processed": sent, "total": total})

        await websocket.send_json({"type": "DBWS_COMPLETE", "total": total, "processed": sent})
    except WebSocketDisconnect:
        return
    except Exception as exc:
        try:
            await websocket.send_json({"type": "DBWS_ERROR", "message": str(exc)})
        except Exception:
            pass
    finally:
        if control_task and not control_task.done():
            control_task.cancel()


class BacktestRequest(BaseModel):
    model: str = "xgboost"
    model_path: Optional[str] = None
    symbol: str = "NIFTY"
    start: str = "2026-11-25"
    end: str = "2026-11-25"
    mode: str = "option"
    target: float = 40.0
    sl: float = 15.0
    prob: float = 0.48
    margin: float = 0.05
    cooldown: int = 5
    exit_mode: str = "sl_hit"
    reversal_exit: bool = False
    lots: int = 1
    capital: Optional[float] = None
    max_lots: int = 25
    est_option_charges: bool = False
    est_option_prem: float = 150.0
    est_delta: float = 0.50
    adx_min: Optional[float] = None
    adx_max: Optional[float] = None
    rsi_min: Optional[float] = None
    rsi_max: Optional[float] = None
    time_from: str = "09:20"
    time_to: str = "15:00"


def _to_chart_ts(ts: pd.Timestamp) -> int:
    return int(pd.Timestamp(ts).tz_localize("UTC").timestamp())


@app.get("/api/models")
def api_models():
    if not DEFAULT_ARTIFACTS_DIR.exists():
        return {"models": []}
    model_files = sorted(
        list(DEFAULT_ARTIFACTS_DIR.glob("*.joblib")) + list(DEFAULT_ARTIFACTS_DIR.glob("*.cbm")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    split_children = set()
    for p in model_files:
        mp = p.with_name(f"{p.stem}_meta.json")
        if mp.exists():
            try:
                meta = json.loads(mp.read_text())
                if meta.get("split_directions"):
                    if meta.get("call_model_file"):
                        split_children.add(str(meta["call_model_file"]))
                    if meta.get("put_model_file"):
                        split_children.add(str(meta["put_model_file"]))
            except Exception:
                pass

    items = []
    for p in model_files:
        if p.name in split_children:
            continue
        mtype = "xgboost" if p.suffix == ".joblib" else "catboost"
        meta_path = p.with_name(f"{p.stem}_meta.json")
        label = p.name
        is_split = False
        m_setups = []
        m_tgt = None
        m_sl = None
        m_barrier = "fixed_pts"
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text())
                is_split = bool(meta.get("split_directions"))
                m_setups = list(meta.get("setups") or [])
                m_tgt = meta.get("target_pts")
                m_sl = meta.get("sl_pts")
                m_barrier = str(meta.get("barrier_mode") or "fixed_pts")
                sc = meta.get("scorecard", {})
                va = meta.get("val_accuracy")
                hc55 = sc.get("high_conf_055_precision")
                oos_auc = (meta.get("oos") or {}).get("auc")
                parts = [p.name]
                if is_split:
                    parts.append("Split CALL+PUT")
                if oos_auc is not None:
                    parts.append(f"OOS AUC={float(oos_auc):.3f}")
                if va is not None:
                    parts.append(f"Val={va*100:.1f}%")
                if hc55 is not None:
                    parts.append(f"HC55={hc55*100:.1f}%")
                label = " | ".join(parts)
            except Exception:
                pass
        items.append({
            "filename": p.name, "path": str(p), "model_type": mtype, "label": label,
            "split_directions": is_split, "setups": m_setups, "target_pts": m_tgt, "sl_pts": m_sl, "barrier_mode": m_barrier,
        })
    return {"models": items}


@app.post("/api/backtest")
def api_backtest(req: BacktestRequest):
    try:
        resolved_model = req.model
        resolved_path = None
        if req.model_path:
            candidate = DEFAULT_ARTIFACTS_DIR / Path(req.model_path).name
            if not candidate.exists():
                raise FileNotFoundError(f"Model version not found: {candidate.name}")
            resolved_path = str(candidate)
            resolved_model = "xgboost" if candidate.suffix == ".joblib" else "catboost"

        res = run_backtest(
            model_type=resolved_model,
            model_path=resolved_path,
            symbol=req.symbol,
            start_date=req.start,
            end_date=req.end,
            mode=req.mode,
            target_pts=req.target,
            sl_pts=req.sl,
            prob_threshold=req.prob,
            prob_margin=req.margin,
            cooldown_bars=req.cooldown,
            exit_mode=req.exit_mode,
            exit_on_reversal=req.reversal_exit,
            lots=req.lots,
            initial_capital=req.capital,
            max_lots=req.max_lots,
            est_option_charges=req.est_option_charges,
            est_option_prem=req.est_option_prem,
            est_delta=req.est_delta,
            adx_min=req.adx_min,
            adx_max=req.adx_max,
            rsi_min=req.rsi_min,
            rsi_max=req.rsi_max,
            time_from=req.time_from or "09:20",
            time_to=req.time_to or "15:00",
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    df = res["candles"]
    candles = [
        {
            "time": _to_chart_ts(r.timestamp),
            "open": round(float(r.open), 2),
            "high": round(float(r.high), 2),
            "low": round(float(r.low), 2),
            "close": round(float(r.close), 2),
        }
        for r in df.itertuples(index=False)
    ]

    from self_engine.core import lot_size
    unit_lot = max(1, lot_size(res["symbol"]))
    trades_out = []
    for idx, t in enumerate(res["trades"], 1):
        trades_out.append(
            {
                "idx": idx,
                "entry_ts": _to_chart_ts(t.entry_time),
                "exit_ts": _to_chart_ts(t.exit_time),
                "entry_time": str(t.entry_time),
                "exit_time": str(t.exit_time),
                "entry_hm": t.entry_time.strftime("%H:%M"),
                "direction": t.direction,
                "contract": t.contract,
                "lots": int(t.qty) // unit_lot,
                "entry_price": t.entry_price,
                "exit_price": t.exit_price,
                "points": t.points,
                "qty": t.qty,
                "charges": t.charges,
                "net_pnl": t.net_pnl,
                "prob": t.prob,
                "exit_reason": t.exit_reason,
                "features": t.features,
            }
        )

    return {
        "report": {
            "model_type": res["model_type"],
            "model_path": Path(res["model_path"]).name,
            "symbol": res["symbol"],
            "mode": res["mode"],
            "start": res["start"],
            "end": res["end"],
            "target_pts": res["target_pts"],
            "sl_pts": res["sl_pts"],
            "prob_threshold": res["prob_threshold"],
            "prob_margin": res["prob_margin"],
            "cooldown_bars": res["cooldown_bars"],
            "exit_on_reversal": res["exit_on_reversal"],
            "time_from": res["time_from"],
            "time_to": res["time_to"],
            "adx_min": res["adx_min"],
            "adx_max": res["adx_max"],
            "rsi_min": res["rsi_min"],
            "rsi_max": res["rsi_max"],
            "strict_option": res["strict_option"],
            "slippage_pts": res["slippage_pts"],
            "lots": res["lots"],
            "qty": res["qty"],
            "max_lots": res["max_lots"],
            "use_compounding": res.get("use_compounding", False),
            "initial_capital": res.get("initial_capital"),
            "ending_capital": res.get("ending_capital"),
            "roi_pct": res.get("roi_pct"),
            "min_lots_used": res.get("min_lots_used"),
            "max_lots_used": res.get("max_lots_used"),
            "skipped_insufficient_capital": res.get("skipped_insufficient_capital", 0),
            "max_drawdown": res.get("max_drawdown", 0.0),
            "max_drawdown_pct": res.get("max_drawdown_pct", 0.0),
            "use_est_option_charges": res.get("use_est_option_charges", False),
        },
        "candles": candles,
        "trades": trades_out,
    }


class SaveBacktestRequest(BaseModel):
    name: Optional[str] = None
    data: Dict[str, Any]


@app.post("/api/backtest/save")
def api_backtest_save(req: SaveBacktestRequest):
    SAVED_BACKTESTS_DIR.mkdir(parents=True, exist_ok=True)
    r = req.data.get("report", {})
    raw_name = (req.name or "").strip()
    if not raw_name:
        raw_name = f"{r.get('model_type','model')}_{r.get('symbol','SYM')}_{r.get('start','')}_{r.get('end','')}_{datetime.now().strftime('%H%M%S')}"
    safe_name = re.sub(r"[^a-zA-Z0-9_.-]+", "_", raw_name).strip("_") or "backtest"
    if not safe_name.endswith(".json"):
        safe_name += ".json"
    out_path = SAVED_BACKTESTS_DIR / safe_name
    out_path.write_text(json.dumps(req.data))
    return {"filename": safe_name, "path": str(out_path)}


@app.get("/api/backtest/list")
def api_backtest_list():
    if not SAVED_BACKTESTS_DIR.exists():
        return {"files": []}
    files = sorted(SAVED_BACKTESTS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    return {"files": [p.name for p in files]}


@app.get("/api/backtest/load/{filename}")
def api_backtest_load(filename: str):
    safe_name = Path(filename).name
    target = SAVED_BACKTESTS_DIR / safe_name
    if not target.exists():
        raise HTTPException(status_code=404, detail=f"Saved backtest not found: {safe_name}")
    return json.loads(target.read_text())


HTML_PAGE = """<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <title>Self Engine Backtest UI</title>
  <script src="https://unpkg.com/lightweight-charts@4.2.0/dist/lightweight-charts.standalone.production.js"></script>
  <style>
    body { font-family: monospace; margin: 10px; font-size: 12px; }
    .row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 8px; }
    .box { padding: 7px 9px; border: 1px solid #ccc; margin-bottom: 8px; background: #fafafa; }
    input, select, button { font-family: monospace; padding: 3px 5px; font-size: 12px; }
    input[type="number"] { width: 58px; }
    #chart { width: 100%; height: 480px; border: 1px solid #ccc; margin-bottom: 10px; }
    .tbl-wrap { overflow-x: auto; max-width: 100%; }
    table { width: 100%; border-collapse: collapse; font-size: 11px; white-space: nowrap; }
    th, td { border: 1px solid #ddd; padding: 3px 5px; text-align: left; }
    th { background: #eee; position: sticky; top: 0; }
    .badge { display: inline-block; padding: 1px 6px; border-radius: 3px; font-weight: bold; font-size: 10px; }
    .badge-call { background: #dbeafe; color: #1d4ed8; }
    .badge-put { background: #ffedd5; color: #c2410c; }
    tr.win-row { border-left: 3px solid #16a34a; }
    tr.loss-row { border-left: 3px solid #dc2626; }
    tbody tr { cursor: pointer; }
    tbody tr.selected { outline: 2px solid #2563eb; background: #e8f0fe !important; }
  </style>
</head>
<body>
  <h3>Self Engine Backtest & Loss Inspector</h3>

  <!-- 1. Backtest Execution Bar -->
  <div class="box">
    <div class="row">
      <b>Backtest:</b>
      <label>Model Version:
        <input id="modelSearch" type="search" placeholder="Search model..." oninput="renderFilteredBacktestModels()" style="width:180px;" title="Filter models by name or parameter">
        <select id="modelVersion" style="min-width:300px;" onchange="onModelVersionChange()"></select>
      </label>
      <button onclick="refreshModelList()">↻</button>
      <span id="modelHint" style="font:11.5px sans-serif;color:#475569;background:#f1f5f9;padding:3px 7px;border-radius:5px;display:none"></span>
      <input type="hidden" id="model" value="xgboost" />
      <label>Symbol: <input id="symbol" value="NIFTY" size="7" /></label>
      <label>Start: <input id="start" type="date" value="2026-11-25" onchange="saveStartDate(); if(!document.getElementById('overrideConfig').checked) syncSavedConfig()" /></label>
      <label>End: <input id="end" type="date" value="2026-11-25" /></label>
      <label>Mode:
        <select id="mode">
          <option value="option">option</option>
          <option value="spot">spot</option>
        </select>
      </label>
      <label>Target: <input id="target" type="number" step="0.5" value="40" /></label>
      <label>SL: <input id="sl" type="number" step="0.5" value="15" /></label>
      <label>Exit:
        <select id="exitMode">
          <option value="sl_hit">sl_hit</option>
          <option value="candle_close">candle_close</option>
        </select>
      </label>
      <label>Prob: <input id="prob" type="number" step="0.01" value="0.48" /></label>
      <label>Margin: <input id="margin" type="number" min="0" max="0.99" step="0.01" value="0.05" /></label>
      <label>Cooldown: <input id="cooldown" type="number" min="0" value="5" /></label>
      <label>Lots: <input id="lots" type="number" min="1" value="1" /></label>
      <label><input id="compounding" type="checkbox" onchange="onCompoundingChange()" /> Compounding</label>
      <label>Capital: <input id="capital" type="number" step="1000" placeholder="off" style="width:72px;" /></label>
      <label>MaxLots: <input id="maxLots" type="number" min="1" value="25" /></label>
      <label><input id="estOptChg" type="checkbox" /> Est.OptChg</label>
      <label><input id="reversal" type="checkbox" /> Reversal Exit</label>
    </div>
    <div class="row" style="margin-bottom:0;">
      <b>Entry Guards (optional):</b>
      <label>Time: <input id="btTimeFrom" value="09:20" size="5" />-<input id="btTimeTo" value="15:00" size="5" /></label>
      <label>ADX: <input id="btAdxMin" type="number" step="0.5" placeholder="min" />-<input id="btAdxMax" type="number" step="0.5" placeholder="max" /></label>
      <label>RSI: <input id="btRsiMin" type="number" step="0.5" placeholder="min" />-<input id="btRsiMax" type="number" step="0.5" placeholder="max" /></label>
      <label><input id="overrideConfig" type="checkbox" onchange="onOverrideConfigChange()" /> Override config</label>
      <button type="button" onclick="syncSavedConfig()">↻ Sync Config</button>
      <button id="runBtn" onclick="runBacktest()">Run Backtest</button>
      <span id="status"></span>
    </div>
    <div id="btProgressWrap" style="display:none;align-items:center;gap:10px;margin:6px 0 4px 0;background:#f8fafc;border:1px solid #cbd5e1;border-radius:6px;padding:6px 10px;">
      <div style="flex:1;height:8px;background:#e2e8f0;border-radius:999px;overflow:hidden;">
        <div id="btProgressFill" style="height:100%;width:10%;background:linear-gradient(90deg,#1d4ed8,#16a34a);transition:width .35s ease;"></div>
      </div>
      <span id="btProgressText" style="font:12px sans-serif;color:#334155;min-width:220px;text-align:right;">Running...</span>
    </div>
    <div class="row" style="margin-top:6px; margin-bottom:0;">
      <b>Save / Load:</b>
      <input id="saveName" placeholder="Optional save name" size="22" />
      <button onclick="saveBacktest()">Save Result</button>
      <select id="savedList" style="min-width:240px;"></select>
      <button onclick="loadSelectedBacktest()">Load Saved</button>
      <button onclick="refreshSavedList()">Refresh List</button>
    </div>
  </div>

  <!-- 2. Instant Filter Bar (no re-run needed) -->
  <div class="box">
    <div class="row" style="margin-bottom:0;">
      <b>Instant Filter (Live):</b>
      <label>Outcome:
        <select id="fOutcome" onchange="applyFilters()">
          <option value="ALL">ALL</option>
          <option value="LOSS">LOSS ONLY</option>
          <option value="WIN">WIN ONLY</option>
        </select>
      </label>
      <label>Dir:
        <select id="fDir" onchange="applyFilters()">
          <option value="ALL">ALL</option>
          <option value="CALL">CALL</option>
          <option value="PUT">PUT</option>
        </select>
      </label>
      <label>Min Prob: <input id="fProbMin" type="number" step="0.01" placeholder="0.48" oninput="applyFilters()" /></label>
      <label>Time: <input id="fTimeFrom" placeholder="09:20" size="5" oninput="applyFilters()" />-<input id="fTimeTo" placeholder="15:00" size="5" oninput="applyFilters()" /></label>
      <label>ADX: <input id="fAdxMin" type="number" step="0.5" placeholder="min" oninput="applyFilters()" />-<input id="fAdxMax" type="number" step="0.5" placeholder="max" oninput="applyFilters()" /></label>
      <label>RSI: <input id="fRsiMin" type="number" step="0.5" placeholder="min" oninput="applyFilters()" />-<input id="fRsiMax" type="number" step="0.5" placeholder="max" oninput="applyFilters()" /></label>
      <label>ATR%: <input id="fAtrMin" type="number" step="0.005" placeholder="min" oninput="applyFilters()" />-<input id="fAtrMax" type="number" step="0.005" placeholder="max" /></label>
      <button onclick="resetFilters()">Reset Filters</button>
      <button onclick="copyFiltersToBacktest()">Apply to Backtest</button>
    </div>
  </div>

  <!-- 3. Auto-Optimize Filters (Client-side sweep on existing backtest results) -->
  <div class="box">
    <div class="row" style="margin-bottom:0;">
      <b>Auto-Optimize Filters (on existing results):</b>
      <label>Min Trades: <input id="optMinTrades" type="number" min="1" placeholder="auto" /></label>
      <label>Min WR%: <input id="optMinWR" type="number" step="1" value="45" /></label>
      <label>Min PF: <input id="optMinPF" type="number" step="0.05" value="1.25" /></label>
      <button onclick="runFilterOptimizer()">Auto-Optimize (2,160 Combos)</button>
      <span id="optStatus"></span>
    </div>
    <div id="optWrap" class="tbl-wrap" style="display:none; margin-top:6px; max-height:220px; overflow-y:auto;">
      <table>
        <thead>
          <tr>
            <th>Rank</th><th>Dir</th><th>Prob&gt;=</th><th>Time</th><th>ADX</th><th>RSI</th>
            <th>Trades</th><th>Days (Win%)</th><th>WR%</th><th>PF</th><th>MaxDD</th><th>Net Pts</th><th>Net PnL</th><th>Score</th>
          </tr>
        </thead>
        <tbody id="optBody"></tbody>
      </table>
    </div>
  </div>

  <div id="summary" class="box">Click "Run Backtest" to load chart and signals.</div>
  <div id="winLossAvg" class="box" style="display:none;"></div>
  <div id="chart"></div>

  <div class="tbl-wrap">
    <table>
      <thead>
        <tr>
          <th>#</th><th>Entry Time</th><th>Exit Time</th><th>Dir</th><th>Contract</th><th>Lots (Qty)</th>
          <th>Entry</th><th>Exit</th><th>Pts</th><th>Charges</th><th>Net PnL</th><th>Exit Reason</th>
          <th>Prob</th><th>pCall</th><th>pPut</th><th>Spot</th>
          <th>RSI14</th><th>ADX14</th><th>+DI</th><th>-DI</th><th>ATR%</th>
          <th>EMA9%</th><th>EMA20%</th><th>E9-20%</th><th>E20-50%</th>
          <th>MACD_H%</th><th>Body</th><th>Rng%</th><th>DayOpen%</th><th>PosDay</th>
        </tr>
      </thead>
      <tbody id="tradesBody"></tbody>
    </table>
  </div>

  <script>
    const chartEl = document.getElementById('chart');
    const chart = LightweightCharts.createChart(chartEl, {
      width: chartEl.clientWidth,
      height: 480,
      timeScale: { timeVisible: true, secondsVisible: false, barSpacing: 7, minBarSpacing: 2, rightOffset: 5 },
      crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
    });
    const candleSeries = chart.addCandlestickSeries({
      upColor: '#16a34a', downColor: '#dc2626',
      borderVisible: false, wickUpColor: '#16a34a', wickDownColor: '#dc2626',
    });

    let lastData = null;
    let candleIndexByTime = new Map();
    let selectedTradeIdx = null;

    function numOrNull(id) {
      const v = document.getElementById(id).value.trim();
      return v === '' ? null : parseFloat(v);
    }

    function renderLoadedData(data, label='Done') {
      lastData = data;
      selectedTradeIdx = null;
      candleIndexByTime = new Map();
      data.candles.forEach((c, idx) => candleIndexByTime.set(c.time, idx));
      candleSeries.setData(data.candles);
      const nBars = data.candles.length;
      if (nBars > 0) {
        chart.timeScale().setVisibleLogicalRange({
          from: Math.max(0, nBars - 220),
          to: nBars + 2,
        });
      }
      applyFilters();
      document.getElementById('status').textContent = label + ' (' + nBars + ' bars)';
    }

    function focusTradeOnChart(tradeIdx) {
      if (!lastData) return;
      const t = lastData.trades.find(x => x.idx === tradeIdx);
      if (!t) return;
      selectedTradeIdx = tradeIdx;
      document.querySelectorAll('#tradesBody tr').forEach(tr => {
        tr.classList.toggle('selected', parseInt(tr.dataset.idx, 10) === tradeIdx);
      });

      const entryIdx = candleIndexByTime.get(t.entry_ts);
      const exitIdx = candleIndexByTime.get(t.exit_ts);
      if (entryIdx !== undefined) {
        const endI = exitIdx !== undefined ? exitIdx : entryIdx;
        const padLeft = 35;
        const padRight = 35;
        const from = Math.max(0, entryIdx - padLeft);
        const to = Math.min(lastData.candles.length + 2, Math.max(endI + padRight, entryIdx + 60));
        chart.timeScale().setVisibleLogicalRange({ from, to });
      }
    }

    let allBacktestModels = [];
    function renderFilteredBacktestModels(preferredValue) {
      const sel = document.getElementById('modelVersion');
      const prev = preferredValue !== undefined ? preferredValue : sel.value;
      const q = (document.getElementById('modelSearch')?.value || '').trim().toLowerCase();
      const filtered = q
        ? allBacktestModels.filter(m => (m.label || '').toLowerCase().includes(q) || (m.filename || '').toLowerCase().includes(q))
        : allBacktestModels;
      sel.innerHTML = filtered.length
        ? filtered.map(m => `<option value="${m.filename}" data-type="${m.model_type}" data-setups="${(m.setups||[]).join(',')}" data-tgt="${m.target_pts??''}" data-sl="${m.sl_pts??''}" data-barrier="${m.barrier_mode||'fixed_pts'}">${m.label}</option>`).join('')
        : '<option value="">(no matching models)</option>';
      if (prev && filtered.some(m => m.filename === prev)) {
        sel.value = prev;
      }
      onModelVersionChange();
    }
    async function refreshModelList() {
      try {
        const prev = document.getElementById('modelVersion').value;
        const resp = await fetch('/api/models');
        const res = await resp.json();
        allBacktestModels = res.models || [];
        renderFilteredBacktestModels(prev);
      } catch (e) {}
    }

    function onModelVersionChange() {
      const sel = document.getElementById('modelVersion');
      const opt = sel.options[sel.selectedIndex];
      const hint = document.getElementById('modelHint');
      if (opt && opt.dataset.type) {
        document.getElementById('model').value = opt.dataset.type;
      }
      if (hint && opt) {
        const parts = [];
        if (opt.dataset.setups) parts.push('Setups: ' + opt.dataset.setups);
        if (opt.dataset.tgt && opt.dataset.sl) {
          const t = parseFloat(opt.dataset.tgt), s = parseFloat(opt.dataset.sl);
          if (opt.dataset.barrier === 'atr_scaled') parts.push(`ATR T${t}/SL${s}`);
          else parts.push(`Spot T${t}/SL${s} (~Opt T${(t*0.5).toFixed(1)}/SL${(s*0.5).toFixed(1)})`);
        }
        hint.textContent = parts.join(' | ');
        hint.style.display = parts.length ? 'inline-block' : 'none';
      }
    }

    async function refreshSavedList(selectFilename = null) {
      try {
        const resp = await fetch('/api/backtest/list');
        const res = await resp.json();
        const sel = document.getElementById('savedList');
        const files = res.files || [];
        sel.innerHTML = files.length
          ? files.map(f => `<option value="${f}">${f}</option>`).join('')
          : '<option value="">(no saved backtests)</option>';
        if (selectFilename && files.includes(selectFilename)) {
          sel.value = selectFilename;
        }
      } catch (e) {}
    }

    async function saveBacktest() {
      if (!lastData) {
        alert('Run or load a backtest first.');
        return;
      }
      const name = document.getElementById('saveName').value.trim();
      const resp = await fetch('/api/backtest/save', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: name || null, data: lastData }),
      });
      const res = await resp.json();
      if (!resp.ok) {
        alert('Save failed: ' + (res.detail || 'error'));
        return;
      }
      document.getElementById('status').textContent = 'Saved: ' + res.filename;
      await refreshSavedList(res.filename);
    }

    async function loadSelectedBacktest() {
      const fn = document.getElementById('savedList').value;
      if (!fn) return;
      document.getElementById('status').textContent = 'Loading...';
      const resp = await fetch('/api/backtest/load/' + encodeURIComponent(fn));
      const data = await resp.json();
      if (!resp.ok) {
        document.getElementById('status').textContent = 'Error: ' + (data.detail || 'load failed');
        return;
      }
      renderLoadedData(data, 'Loaded ' + fn);
    }

    async function runBacktest() {
      const btn = document.getElementById('runBtn');
      const status = document.getElementById('status');
      const pWrap = document.getElementById('btProgressWrap');
      const pFill = document.getElementById('btProgressFill');
      const pText = document.getElementById('btProgressText');
      btn.disabled = true;
      status.textContent = 'Running...';
      pWrap.style.display = 'flex';
      pFill.style.width = '12%';
      const t0 = performance.now();
      pText.textContent = 'Loading candles & running model... (0.0s)';
      const progTimer = setInterval(() => {
        const sec = ((performance.now() - t0) / 1000).toFixed(1);
        const curW = parseFloat(pFill.style.width) || 12;
        if (curW < 88) pFill.style.width = Math.min(88, curW + 4) + '%';
        const stage = sec < 3 ? 'Loading spot & option candles' : (sec < 8 ? 'Scoring setups & simulating trades' : 'Finalizing report');
        pText.textContent = `${stage}... (${sec}s)`;
      }, 450);

      const compoundingOn = document.getElementById('compounding').checked;
      const payload = {
        model: document.getElementById('model').value,
        model_path: document.getElementById('modelVersion').value || null,
        symbol: document.getElementById('symbol').value,
        start: document.getElementById('start').value,
        end: document.getElementById('end').value,
        mode: document.getElementById('mode').value,
        target: parseFloat(document.getElementById('target').value),
        sl: parseFloat(document.getElementById('sl').value),
        exit_mode: document.getElementById('exitMode').value,
        prob: parseFloat(document.getElementById('prob').value),
        margin: parseFloat(document.getElementById('margin').value),
        cooldown: parseInt(document.getElementById('cooldown').value || '5', 10),
        lots: parseInt(document.getElementById('lots').value || '1', 10),
        capital: compoundingOn ? numOrNull('capital') : null,
        max_lots: parseInt(document.getElementById('maxLots').value || '25', 10),
        est_option_charges: document.getElementById('estOptChg').checked,
        reversal_exit: document.getElementById('reversal').checked,
        time_from: document.getElementById('btTimeFrom').value.trim() || '09:20',
        time_to: document.getElementById('btTimeTo').value.trim() || '15:00',
        adx_min: numOrNull('btAdxMin'),
        adx_max: numOrNull('btAdxMax'),
        rsi_min: numOrNull('btRsiMin'),
        rsi_max: numOrNull('btRsiMax'),
      };

      try {
        const resp = await fetch('/api/backtest', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        const data = await resp.json();
        if (!resp.ok) throw new Error(data.detail || 'Backtest failed');
        pFill.style.width = '100%';
        const sec = ((performance.now() - t0) / 1000).toFixed(1);
        pText.textContent = `Complete (${sec}s)`;
        renderLoadedData(data, `Done (${sec}s)`);
      } catch (err) {
        status.textContent = 'Error: ' + err.message;
        pText.textContent = 'Failed: ' + err.message;
      } finally {
        clearInterval(progTimer);
        btn.disabled = false;
        setTimeout(() => { pWrap.style.display = 'none'; }, 2500);
      }
    }

    const CONFIG_FIELD_IDS = [
      'modelVersion', 'mode', 'target', 'sl', 'exitMode', 'prob', 'margin', 'cooldown',
      'lots', 'compounding', 'capital', 'maxLots', 'reversal',
      'btTimeFrom', 'btTimeTo', 'btAdxMin', 'btAdxMax', 'btRsiMin', 'btRsiMax'
    ];
    let savedPaperFunds = null;

    function setConfigFieldsDisabled(disabled) {
      CONFIG_FIELD_IDS.forEach(id => {
        const el = document.getElementById(id);
        if (el) el.disabled = disabled;
      });
    }

    function onCompoundingChange() {
      const capEl = document.getElementById('capital');
      if (document.getElementById('compounding').checked) {
        if (!capEl.value && savedPaperFunds !== null) capEl.value = savedPaperFunds;
      } else {
        capEl.value = '';
      }
    }

    async function onOverrideConfigChange() {
      const override = document.getElementById('overrideConfig').checked;
      setConfigFieldsDisabled(!override);
      if (!override) {
        await syncSavedConfig();
      }
    }

    async function syncSavedConfig() {
      try {
        const startDate = document.getElementById('start').value || '';
        const fundsUrl = startDate ? `/api/paper/funds?date=${encodeURIComponent(startDate)}` : '/api/paper/funds';
        const [cfgResp, fundsResp] = await Promise.all([
          fetch('/api/paper/config'),
          fetch(fundsUrl),
        ]);
        const cfg = await cfgResp.json();
        const funds = await fundsResp.json();
        savedPaperFunds = funds?.opening_balance ?? funds?.balance ?? null;
        if (cfg.symbol) document.getElementById('symbol').value = cfg.symbol;
        const mv = document.getElementById('modelVersion');
        if (cfg.model && Array.from(mv.options).some(o => o.value === cfg.model)) {
          mv.value = cfg.model;
          onModelVersionChange();
        }
        if (cfg.trade_mode) document.getElementById('mode').value = cfg.trade_mode;
        if (cfg.target_points != null) document.getElementById('target').value = cfg.target_points;
        if (cfg.stop_points != null) document.getElementById('sl').value = cfg.stop_points;
        document.getElementById('exitMode').value = cfg.exit_mode || 'sl_hit';
        if (cfg.probability != null) document.getElementById('prob').value = cfg.probability;
        if (cfg.probability_margin != null) document.getElementById('margin').value = cfg.probability_margin;
        if (cfg.cooldown_bars != null) document.getElementById('cooldown').value = cfg.cooldown_bars;
        if (cfg.lots != null) document.getElementById('lots').value = cfg.lots;
        document.getElementById('compounding').checked = !!cfg.compounding;
        document.getElementById('capital').value = cfg.compounding && savedPaperFunds != null ? savedPaperFunds : '';
        document.getElementById('maxLots').value = cfg.max_lots || 25;
        document.getElementById('reversal').checked = !!cfg.exit_on_reversal;
        document.getElementById('btTimeFrom').value = cfg.time_from || '09:20';
        document.getElementById('btTimeTo').value = cfg.time_to || '15:00';
        document.getElementById('btAdxMin').value = cfg.adx_min ?? '';
        document.getElementById('btAdxMax').value = cfg.adx_max ?? '';
        document.getElementById('btRsiMin').value = cfg.rsi_min ?? '';
        document.getElementById('btRsiMax').value = cfg.rsi_max ?? '';
        setConfigFieldsDisabled(!document.getElementById('overrideConfig').checked);
      } catch (e) {}
    }

    const BT_START_LS_KEY = 'self_engine_bt_start_v1';
    function saveStartDate() {
      try {
        const v = document.getElementById('start').value;
        if (v) localStorage.setItem(BT_START_LS_KEY, v);
      } catch (e) {}
    }

    (async function initBacktestPage() {
      try {
        const savedStart = localStorage.getItem(BT_START_LS_KEY);
        if (savedStart) document.getElementById('start').value = savedStart;
      } catch (e) {}
      document.getElementById('end').value = new Date().toLocaleDateString('en-CA');
      await refreshModelList();
      await syncSavedConfig();
      await refreshSavedList();
    })();

    function applyFilters() {
      if (!lastData) return;
      const outcome = document.getElementById('fOutcome').value;
      const dir = document.getElementById('fDir').value;
      const pMin = numOrNull('fProbMin');
      const tFrom = document.getElementById('fTimeFrom').value.trim();
      const tTo = document.getElementById('fTimeTo').value.trim();
      const adxMin = numOrNull('fAdxMin');
      const adxMax = numOrNull('fAdxMax');
      const rsiMin = numOrNull('fRsiMin');
      const rsiMax = numOrNull('fRsiMax');
      const atrMin = numOrNull('fAtrMin');
      const atrMax = numOrNull('fAtrMax');

      const filtered = lastData.trades.filter(t => {
        const f = t.features || {};
        if (outcome === 'WIN' && t.points <= 0) return false;
        if (outcome === 'LOSS' && t.points > 0) return false;
        if (dir !== 'ALL' && t.direction !== dir) return false;
        if (pMin !== null && t.prob < pMin) return false;
        if (tFrom && t.entry_hm < tFrom) return false;
        if (tTo && t.entry_hm > tTo) return false;
        if (adxMin !== null && (f.adx_14 ?? 0) < adxMin) return false;
        if (adxMax !== null && (f.adx_14 ?? 0) > adxMax) return false;
        if (rsiMin !== null && (f.rsi_14 ?? 0) < rsiMin) return false;
        if (rsiMax !== null && (f.rsi_14 ?? 0) > rsiMax) return false;
        if (atrMin !== null && (f.atr_14_pct ?? 0) < atrMin) return false;
        if (atrMax !== null && (f.atr_14_pct ?? 0) > atrMax) return false;
        return true;
      });

      // Recalculate KPIs for filtered trades
      const r = lastData.report;
      const n = filtered.length;
      const wins = filtered.filter(t => t.points > 0);
      const losses = filtered.filter(t => t.points <= 0);
      const wr = n > 0 ? (wins.length / n * 100) : 0;
      const gain = wins.reduce((s, t) => s + t.points, 0);
      const loose = Math.abs(losses.reduce((s, t) => s + t.points, 0));
      const netPts = filtered.reduce((s, t) => s + t.points, 0);
      const grossPnl = filtered.reduce((s, t) => s + (t.net_pnl + t.charges), 0);
      const chg = filtered.reduce((s, t) => s + t.charges, 0);
      const netPnl = filtered.reduce((s, t) => s + t.net_pnl, 0);

      const capStr = r.use_compounding
        ? ` &nbsp;|&nbsp; Capital: <b>₹${Number(r.initial_capital).toFixed(0)} → ₹${Number(r.ending_capital).toFixed(0)} (${r.roi_pct >= 0 ? '+' : ''}${Number(r.roi_pct).toFixed(2)}%)</b> | Lots: <b>${r.min_lots_used}-${r.max_lots_used}</b> | DD: <b>₹${Number(r.max_drawdown).toFixed(0)} (${Number(r.max_drawdown_pct).toFixed(1)}%)</b> | LowCapSkip: ${r.skipped_insufficient_capital}`
        : ` &nbsp;|&nbsp; MaxDD: <b>₹${Number(r.max_drawdown || 0).toFixed(0)}</b>`;
      const chgLbl = r.use_est_option_charges ? ' (est. 0.5δ opt)' : '';
      document.getElementById('summary').innerHTML =
        `<b>${r.model_type.toUpperCase()} | ${r.symbol} | ${r.mode.toUpperCase()}</b> (${r.start} to ${r.end}, ${r.lots} lot=${r.qty} qty) &nbsp;|&nbsp; ` +
        `Model: <code>${r.model_path || 'default'}</code> &nbsp;|&nbsp; ` +
        `T/SL: ${Number(r.target_pts).toFixed(1)}/${Number(r.sl_pts).toFixed(1)} &nbsp;|&nbsp; ` +
        `Prob/Margin: ${Number(r.prob_threshold).toFixed(2)}/${Number(r.prob_margin).toFixed(2)} &nbsp;|&nbsp; ` +
        `Cooldown: ${r.cooldown_bars} bars &nbsp;|&nbsp; Reversal: ${r.exit_on_reversal ? 'on' : 'off'} &nbsp;|&nbsp; ` +
        `Window: ${r.time_from}-${r.time_to} &nbsp;|&nbsp; ` +
        `ADX: ${r.adx_min ?? 'off'}..${r.adx_max ?? 'off'} RSI: ${r.rsi_min ?? 'off'}..${r.rsi_max ?? 'off'} &nbsp;|&nbsp; ` +
        `Strict option: ${r.strict_option ? 'on' : 'off'} &nbsp;|&nbsp; ` +
        `Showing <b>${n}</b> / ${lastData.trades.length} Trades (${wins.length}W / ${losses.length}L) &nbsp;|&nbsp; ` +
        `Win Rate: <b>${wr.toFixed(2)}%</b> &nbsp;|&nbsp; ` +
        `Gain: <b style="color:#16a34a">+${gain.toFixed(2)}</b> &nbsp;|&nbsp; ` +
        `Loose: <b style="color:#dc2626">-${loose.toFixed(2)}</b> &nbsp;|&nbsp; ` +
        `Net Pts: <b>${netPts >= 0 ? '+' : ''}${netPts.toFixed(2)}</b> &nbsp;|&nbsp; ` +
        `Gross: <b>₹${grossPnl.toFixed(2)}</b> &nbsp;|&nbsp; ` +
        `Charges${chgLbl}: <b>₹${chg.toFixed(2)}</b> &nbsp;|&nbsp; ` +
        `Net PnL: <b style="color:${netPnl >= 0 ? '#16a34a' : '#dc2626'}">₹${netPnl.toFixed(2)}</b>${capStr}`;

      // Win vs Loss feature averages
      const avgBox = document.getElementById('winLossAvg');
      if (n > 0) {
        const avg = (arr, fn) => arr.length ? (arr.reduce((s, x) => s + fn(x), 0) / arr.length) : 0;
        const keys = [
          ['Prob', t => t.prob, 3],
          ['RSI14', t => (t.features?.rsi_14 ?? 0), 1],
          ['ADX14', t => (t.features?.adx_14 ?? 0), 1],
          ['ATR%', t => (t.features?.atr_14_pct ?? 0), 3],
          ['E9-20%', t => (t.features?.ema9_20_spread_pct ?? 0), 3],
          ['E20-50%', t => (t.features?.ema20_50_spread_pct ?? 0), 3],
          ['Body', t => (t.features?.body_ratio ?? 0), 2],
          ['DayOpen%', t => (t.features?.dist_day_open_pct ?? 0), 2],
          ['PosDay', t => (t.features?.pos_in_day_range ?? 0), 2],
        ];
        avgBox.style.display = 'block';
        avgBox.innerHTML =
          `<b>WIN vs LOSS Avg (${wins.length}W vs ${losses.length}L):</b> ` +
          keys.map(([lbl, fn, dec]) =>
            `${lbl}: <span style="color:#16a34a">${avg(wins, fn).toFixed(dec)}</span> vs <span style="color:#dc2626">${avg(losses, fn).toFixed(dec)}</span>`
          ).join(' &nbsp;|&nbsp; ');
      } else {
        avgBox.style.display = 'none';
      }

      // Update chart markers for filtered trades
      const markers = [];
      filtered.forEach(t => {
        const isCall = t.direction === 'CALL';
        markers.push({
          time: t.entry_ts,
          position: isCall ? 'belowBar' : 'aboveBar',
          color: isCall ? '#16a34a' : '#dc2626',
          shape: isCall ? 'arrowUp' : 'arrowDown',
          text: `#${t.idx} ${t.direction}`,
        });
        markers.push({
          time: t.exit_ts,
          position: isCall ? 'aboveBar' : 'belowBar',
          color: t.points > 0 ? '#2563eb' : '#ea580c',
          shape: 'circle',
          text: `#${t.idx} ${t.points >= 0 ? '+' : ''}${t.points.toFixed(1)}`,
        });
      });
      markers.sort((a, b) => a.time - b.time);
      candleSeries.setMarkers(markers);

      // Update table
      const fmt = (v, d=2) => (v === undefined || v === null) ? '-' : Number(v).toFixed(d);
      document.getElementById('tradesBody').innerHTML = filtered.map(t => {
        const f = t.features || {};
        const rowCls = t.points > 0 ? 'win-row' : 'loss-row';
        const dirBadge = t.direction === 'CALL'
          ? '<span class="badge badge-call">CALL</span>'
          : '<span class="badge badge-put">PUT</span>';
        return `
          <tr class="${rowCls} ${selectedTradeIdx === t.idx ? 'selected' : ''}" data-idx="${t.idx}" onclick="focusTradeOnChart(${t.idx})">
            <td>${t.idx}</td>
            <td>${t.entry_time}</td>
            <td>${t.exit_time}</td>
            <td>${dirBadge}</td>
            <td>${t.contract}</td>
            <td>${t.lots ?? (t.qty && lastData?.report?.lots && lastData?.report?.qty ? Math.round(t.qty / (lastData.report.qty / lastData.report.lots)) : '-')} (${t.qty ?? ''})</td>
            <td>${t.entry_price.toFixed(2)}</td>
            <td>${t.exit_price.toFixed(2)}</td>
            <td style="color:${t.points > 0 ? '#16a34a' : '#dc2626'}">${t.points >= 0 ? '+' : ''}${t.points.toFixed(2)}</td>
            <td>₹${t.charges.toFixed(2)}</td>
            <td style="color:${t.net_pnl >= 0 ? '#16a34a' : '#dc2626'}">${t.net_pnl >= 0 ? '+' : ''}₹${t.net_pnl.toFixed(2)}</td>
            <td>${t.exit_reason}</td>
            <td>${t.prob.toFixed(3)}</td>
            <td>${fmt(f.p_call, 3)}</td>
            <td>${fmt(f.p_put, 3)}</td>
            <td>${fmt(f.spot, 2)}</td>
            <td>${fmt(f.rsi_14, 1)}</td>
            <td>${fmt(f.adx_14, 1)}</td>
            <td>${fmt(f.plus_di, 1)}</td>
            <td>${fmt(f.minus_di, 1)}</td>
            <td>${fmt(f.atr_14_pct, 3)}</td>
            <td>${fmt(f.ema9_dist_pct, 3)}</td>
            <td>${fmt(f.ema20_dist_pct, 3)}</td>
            <td>${fmt(f.ema9_20_spread_pct, 3)}</td>
            <td>${fmt(f.ema20_50_spread_pct, 3)}</td>
            <td>${fmt(f.macd_hist_pct, 4)}</td>
            <td>${fmt(f.body_ratio, 2)}</td>
            <td>${fmt(f.range_pct, 3)}</td>
            <td>${fmt(f.dist_day_open_pct, 2)}</td>
            <td>${fmt(f.pos_in_day_range, 2)}</td>
          </tr>
        `;
      }).join('');
    }

    function resetFilters() {
      ['fProbMin', 'fTimeFrom', 'fTimeTo', 'fAdxMin', 'fAdxMax', 'fRsiMin', 'fRsiMax', 'fAtrMin', 'fAtrMax'].forEach(id => {
        document.getElementById(id).value = '';
      });
      document.getElementById('fOutcome').value = 'ALL';
      document.getElementById('fDir').value = 'ALL';
      applyFilters();
    }

    function copyFiltersToBacktest() {
      document.getElementById('overrideConfig').checked = true;
      setConfigFieldsDisabled(false);
      if (document.getElementById('fProbMin').value) document.getElementById('prob').value = document.getElementById('fProbMin').value;
      if (document.getElementById('fTimeFrom').value) document.getElementById('btTimeFrom').value = document.getElementById('fTimeFrom').value;
      if (document.getElementById('fTimeTo').value) document.getElementById('btTimeTo').value = document.getElementById('fTimeTo').value;
      document.getElementById('btAdxMin').value = document.getElementById('fAdxMin').value;
      document.getElementById('btAdxMax').value = document.getElementById('fAdxMax').value;
      document.getElementById('btRsiMin').value = document.getElementById('fRsiMin').value;
      document.getElementById('btRsiMax').value = document.getElementById('fRsiMax').value;
      runBacktest();
    }

    let optTopRows = [];

    function runFilterOptimizer() {
      if (!lastData || !lastData.trades || !lastData.trades.length) {
        alert('Run or load a backtest first.');
        return;
      }
      const t0 = performance.now();
      const trades = lastData.trades;
      const allDays = new Set(trades.map(t => t.entry_time.slice(0, 10)));
      const minTradesInput = numOrNull('optMinTrades');
      const minTrades = minTradesInput !== null ? minTradesInput : Math.max(4, Math.ceil(allDays.size * 0.5));
      const minWR = numOrNull('optMinWR') ?? 45;
      const minPF = numOrNull('optMinPF') ?? 1.25;

      const dirs = ['ALL', 'CALL', 'PUT'];
      const probs = [null, 0.45, 0.48, 0.50, 0.52, 0.55];
      const times = [['', ''], ['09:20', '11:30'], ['09:30', '14:30'], ['10:00', '14:30'], ['09:30', '15:00']];
      const adxs = [[null, null], [15, null], [18, null], [20, null], [16, 30], [null, 35]];
      const rsis = [[null, null], [45, 65], [40, 70], [35, 65]];

      const results = [];
      let totalCombos = 0;

      for (const dir of dirs) {
        for (const pMin of probs) {
          for (const [tFrom, tTo] of times) {
            for (const [aMin, aMax] of adxs) {
              for (const [rMin, rMax] of rsis) {
                totalCombos++;
                let n = 0, wins = 0, gainPnl = 0, lossPnl = 0, netPnl = 0, netPts = 0;
                let eq = 0, peak = 0, maxDD = 0;
                const dayPnl = new Map();

                for (let i = 0; i < trades.length; i++) {
                  const t = trades[i];
                  if (dir !== 'ALL' && t.direction !== dir) continue;
                  if (pMin !== null && t.prob < pMin) continue;
                  if (tFrom && t.entry_hm < tFrom) continue;
                  if (tTo && t.entry_hm > tTo) continue;
                  const f = t.features || {};
                  const adx = f.adx_14 ?? 0;
                  const rsi = f.rsi_14 ?? 0;
                  if (aMin !== null && adx < aMin) continue;
                  if (aMax !== null && adx > aMax) continue;
                  if (rMin !== null && rsi < rMin) continue;
                  if (rMax !== null && rsi > rMax) continue;

                  n++;
                  if (t.points > 0) wins++;
                  if (t.net_pnl > 0) gainPnl += t.net_pnl;
                  else lossPnl += Math.abs(t.net_pnl);
                  netPnl += t.net_pnl;
                  netPts += t.points;

                  eq += t.net_pnl;
                  if (eq > peak) peak = eq;
                  const dd = peak - eq;
                  if (dd > maxDD) maxDD = dd;

                  const d = t.entry_time.slice(0, 10);
                  dayPnl.set(d, (dayPnl.get(d) || 0) + t.net_pnl);
                }

                if (n < minTrades || netPnl <= 0) continue;
                const wr = (wins / n) * 100;
                if (wr < minWR) continue;
                const pf = lossPnl > 0 ? (gainPnl / lossPnl) : (gainPnl > 0 ? 9.99 : 0);
                if (pf < minPF) continue;

                const activeDays = dayPnl.size;
                let posDays = 0;
                dayPnl.forEach(v => { if (v > 0) posDays++; });
                const posDayRatio = activeDays > 0 ? (posDays / activeDays) : 0;
                const score = (netPnl / Math.max(maxDD, 1000)) * Math.min(pf, 5.0) * Math.sqrt(n) * (0.5 + posDayRatio);

                results.push({
                  dir, pMin, tFrom, tTo, aMin, aMax, rMin, rMax,
                  n, wins, wr, pf, maxDD, netPts, netPnl, activeDays, posDays, posDayRatio, score
                });
              }
            }
          }
        }
      }

      results.sort((a, b) => b.score - a.score);
      optTopRows = results.slice(0, 15);
      const elapsed = (performance.now() - t0).toFixed(0);
      document.getElementById('optStatus').textContent =
        `Swept ${totalCombos.toLocaleString()} combos in ${elapsed}ms | ${results.length} passed gates (minT=${minTrades}, WR>=${minWR}%, PF>=${minPF})`;

      const wrap = document.getElementById('optWrap');
      const body = document.getElementById('optBody');
      wrap.style.display = 'block';
      if (!optTopRows.length) {
        body.innerHTML = '<tr><td colspan="14">No combinations passed the minimum gates. Try lowering Min Trades / Min WR% / Min PF.</td></tr>';
        return;
      }
      body.innerHTML = optTopRows.map((r, idx) => {
        const tStr = (r.tFrom || r.tTo) ? `${r.tFrom || '09:20'}-${r.tTo || '15:00'}` : 'ALL';
        const aStr = (r.aMin !== null || r.aMax !== null) ? `${r.aMin ?? ''}-${r.aMax ?? ''}` : 'ALL';
        const rStr = (r.rMin !== null || r.rMax !== null) ? `${r.rMin ?? ''}-${r.rMax ?? ''}` : 'ALL';
        const dirBadge = r.dir === 'CALL'
          ? '<span class="badge badge-call">CALL</span>'
          : (r.dir === 'PUT' ? '<span class="badge badge-put">PUT</span>' : 'ALL');
        return `
          <tr onclick="applyOptRow(${idx})">
            <td>#${idx + 1}</td>
            <td>${dirBadge}</td>
            <td>${r.pMin !== null ? r.pMin.toFixed(2) : 'ALL'}</td>
            <td>${tStr}</td>
            <td>${aStr}</td>
            <td>${rStr}</td>
            <td>${r.n} (${r.wins}W/${r.n - r.wins}L)</td>
            <td>${r.activeDays}d (${(r.posDayRatio * 100).toFixed(0)}% pos)</td>
            <td><b>${r.wr.toFixed(1)}%</b></td>
            <td>${r.pf.toFixed(2)}</td>
            <td>₹${r.maxDD.toFixed(0)}</td>
            <td>${r.netPts >= 0 ? '+' : ''}${r.netPts.toFixed(1)}</td>
            <td style="color:#16a34a"><b>+₹${r.netPnl.toFixed(0)}</b></td>
            <td>${r.score.toFixed(2)}</td>
          </tr>
        `;
      }).join('');
    }

    function applyOptRow(idx) {
      const r = optTopRows[idx];
      if (!r) return;
      document.getElementById('fOutcome').value = 'ALL';
      document.getElementById('fDir').value = r.dir;
      document.getElementById('fProbMin').value = r.pMin !== null ? r.pMin : '';
      document.getElementById('fTimeFrom').value = r.tFrom;
      document.getElementById('fTimeTo').value = r.tTo;
      document.getElementById('fAdxMin').value = r.aMin !== null ? r.aMin : '';
      document.getElementById('fAdxMax').value = r.aMax !== null ? r.aMax : '';
      document.getElementById('fRsiMin').value = r.rMin !== null ? r.rMin : '';
      document.getElementById('fRsiMax').value = r.rMax !== null ? r.rMax : '';
      applyFilters();
    }
  </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def index():
    return HTML_PAGE.replace("<body>", '<body><div style="position:fixed;right:12px;top:10px;z-index:99;display:flex;gap:8px"><a href="/train" style="background:#7e22ce;color:white;padding:9px 12px;border-radius:8px;text-decoration:none;font:13px sans-serif">Training Lab</a><a href="/paper" style="background:#1d4ed8;color:white;padding:9px 12px;border-radius:8px;text-decoration:none;font:13px sans-serif">Open Paper Trading</a></div>', 1)


@app.get("/paper", response_class=HTMLResponse)
def paper_index():
    if not PAPER_UI_PATH.exists():
        raise HTTPException(status_code=500, detail="Paper Trading UI is missing")
    return PAPER_UI_PATH.read_text()


@app.get("/simulation", response_class=HTMLResponse)
def paper_simulation_index():
    return PAPER_SIMULATION_HTML


@app.get("/train", response_class=HTMLResponse)
def train_index():
    if not TRAIN_UI_PATH.exists():
        raise HTTPException(status_code=500, detail="Training Lab UI is missing")
    return TRAIN_UI_PATH.read_text()


PAPER_SIMULATION_HTML = r"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Self Engine · Paper Simulation</title><script src="https://unpkg.com/lightweight-charts@4.2.0/dist/lightweight-charts.standalone.production.js"></script>
<style>
body{margin:0;background:#080d18;color:#e8eef8;font:14px system-ui,sans-serif}.shell{max-width:1450px;margin:auto;padding:20px}.row{display:flex;gap:12px;align-items:end;flex-wrap:wrap}.box{background:#101827;border:1px solid #26354b;border-radius:10px;padding:14px;margin:12px 0}label{display:grid;gap:5px;color:#aab9cc;font-size:12px}input,select,button{background:#0b1321;color:#e8eef8;border:1px solid #34445b;border-radius:7px;padding:9px}button{cursor:pointer;background:#1d4ed8}button.stop{background:#9f1239}.field{min-width:130px}.field.model{min-width:290px}#chart{height:390px}.metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:9px}.metric{background:#141f31;padding:12px;border-radius:8px}.metric small{display:block;color:#9aacc1}.metric b{font-size:20px}table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:9px;border-bottom:1px solid #26354b}#status{color:#93c5fd}a{color:#60a5fa}
</style></head><body><div class="shell"><header class="row" style="justify-content:space-between"><div><h2>Paper Simulation · Historical DBWS</h2><div>Replays stored NIFTY spot ticks, persisted option ticks when available, and recorded option quote snapshots through the isolated live paper strategy. The chart displays 1-minute candles built from spot ticks.</div></div><nav><a href="/paper">Live Paper Trading</a> · <a href="/">Backtest</a> · <a href="/train">Training Lab</a></nav></header>
<section class="box"><div class="row">
<label class="field">Session date<input id="date" type="date" onchange="syncSimCapital()"></label><label class="field">Start time<input id="start" type="time" value="09:15"></label><label class="field">End time<input id="end" type="time" value="15:30"></label>
<label class="field">Replay speed · minutes/sec<input id="speed" type="number" min="0.1" step="1" value="60"></label><label class="field model">CatBoost / XGBoost model<input id="modelSearch" type="search" placeholder="Search model..." oninput="renderSimModels()" style="margin-bottom:4px"><select id="model"></select></label>
<label class="field">Trade instrument<select id="mode"><option value="option">ATM Option (default)</option><option value="spot">Spot</option></select></label><label class="field">Probability<input id="prob" type="number" min="0.01" max="0.99" step="0.01" value="0.48"></label><label class="field">Probability margin<input id="margin" type="number" min="0" max="0.99" step="0.01" value="0.05"></label><label class="field">Opposite signal exit<select id="reversal"><option value="false">Disabled</option><option value="true">Enabled</option></select></label>
<label class="field">Target points<input id="target" type="number" step="0.5" value="40"></label><label class="field">Stop points<input id="stop" type="number" step="0.5" value="40"></label><label class="field">Exit mode<select id="exitMode"><option value="sl_hit">On SL/Target hit</option><option value="candle_close">On candle close</option></select></label><label class="field">Cooldown candles<input id="cooldown" type="number" step="1" value="5"></label><label class="field">Compounding<select id="compounding"><option value="false">Fixed lots</option><option value="true">Compound capital</option></select></label><label class="field">Initial capital<input id="capital" type="number" step="100" min="0"></label><label class="field">Max lots<input id="maxLots" type="number" min="1" step="1" value="25"></label>
<button onclick="startSim()">Start simulation</button><button class="stop" onclick="stopSim()">Stop</button></div><p id="status">Ready. This replay does not alter the live paper account.</p></section>
<section class="box"><div id="chart"></div></section><section class="box metrics" id="metrics"></section>
<section class="box"><h3>Open position</h3><div id="openPosition">None</div></section>
<section class="box"><h3>Spot signal audit</h3><div style="max-height:360px;overflow:auto"><table><thead><tr><th>Candle</th><th>Candidate</th><th>Probability</th><th>pCall</th><th>pPut</th><th>Setup</th><th>Decision</th></tr></thead><tbody id="signals"></tbody></table></div></section>
<section class="box"><h3>Simulation trades</h3><div style="overflow:auto"><table><thead><tr><th>Entry</th><th>Exit</th><th>Side</th><th>Contract</th><th>Lots (Qty)</th><th>Entry px</th><th>Exit px</th><th>Points</th><th>Charges</th><th>Net P&amp;L</th><th>Reason</th></tr></thead><tbody id="trades"></tbody></table></div></section></div>
<script>
let chart,series,lastProgress=-1; const $=id=>document.getElementById(id);
function initChart(){chart=LightweightCharts.createChart($('chart'),{layout:{background:{color:'#101827'},textColor:'#cbd5e1'},grid:{vertLines:{color:'#1e293b'},horzLines:{color:'#1e293b'}},timeScale:{timeVisible:true,secondsVisible:false},rightPriceScale:{borderColor:'#334155'}});series=chart.addCandlestickSeries({upColor:'#34d399',downColor:'#fb7185',borderVisible:false,wickUpColor:'#34d399',wickDownColor:'#fb7185'});new ResizeObserver(()=>chart.applyOptions({width:$('chart').clientWidth})).observe($('chart'));}
async function api(url,opt){const r=await fetch(url,opt);const d=await r.json();if(!r.ok)throw Error(d.detail||r.statusText);return d}
async function syncSimCapital(){try{const f=await api('/api/paper/funds?date='+encodeURIComponent($('date').value));$('capital').value=f.opening_balance??f.balance??25000;}catch(e){}}
let allSimModels=[];function renderSimModels(preferred){const sel=$('model');const prev=preferred!==undefined?preferred:sel.value;const q=($('modelSearch')?.value||'').trim().toLowerCase();const filtered=q?allSimModels.filter(m=>(m.label||'').toLowerCase().includes(q)||(m.filename||'').toLowerCase().includes(q)):allSimModels;sel.innerHTML=filtered.length?filtered.map(m=>`<option value="${m.filename}">${m.label}</option>`).join(''):'<option value="">(no matching models)</option>';if(prev&&filtered.some(m=>m.filename===prev))sel.value=prev;}
async function init(){initChart();$('date').value=new Date().toISOString().slice(0,10);const [cfg,mods]=await Promise.all([api('/api/paper/config'),api('/api/paper/models')]);allSimModels=mods.models||[];renderSimModels(cfg.model);$('mode').value=cfg.trade_mode;$('prob').value=cfg.probability;$('margin').value=cfg.probability_margin??0.05;$('reversal').value=String(!!cfg.exit_on_reversal);$('target').value=cfg.target_points;$('stop').value=cfg.stop_points;$('exitMode').value=cfg.exit_mode||'sl_hit';$('cooldown').value=cfg.cooldown_bars;$('compounding').value=String(!!cfg.compounding);$('maxLots').value=cfg.max_lots||25;await syncSimCapital();await poll();setInterval(poll,700);}
async function startSim(){try{const result=await api('/api/paper-simulation/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({date:$('date').value,start_time:$('start').value,end_time:$('end').value,speed:Number($('speed').value),initial_capital:$('capital').value?Number($('capital').value):null,config:{model:$('model').value,trade_mode:$('mode').value,probability:Number($('prob').value),probability_margin:Number($('margin').value),exit_on_reversal:$('reversal').value==='true',target_points:Number($('target').value),stop_points:Number($('stop').value),exit_mode:$('exitMode').value,cooldown_bars:Number($('cooldown').value),compounding:$('compounding').value==='true',max_lots:Number($('maxLots').value)}})});$('status').textContent=`${result.status} · ${result.date} ${result.start_time}–${result.end_time}`;}catch(e){$('status').textContent=e.message;}}
async function stopSim(){try{const x=await api('/api/paper-simulation/stop',{method:'POST'});$('status').textContent=`${x.status} · stopped`;}catch(e){$('status').textContent=e.message;}}
function fmt(n){return Number(n||0).toLocaleString('en-IN',{minimumFractionDigits:2,maximumFractionDigits:2})}
function replayChartTime(value){const s=String(value||'');const zoned=/[zZ]$|[+-]\d{2}:?\d{2}$/.test(s);return Date.parse(zoned?s:s+'Z');}
async function poll(){try{const x=await api('/api/paper-simulation/state');$('status').textContent=`${x.status}${x.date?' · '+x.date:''} · ${x.processed||0}/${x.total||0} feed events${x.spot_ticks?` · ${x.spot_ticks.toLocaleString()} spot ticks`:''}${x.option_ticks?` · ${x.option_ticks.toLocaleString()} option ticks`:x.option_snapshots?' · NO stored option ticks':''}${x.option_snapshots?` · ${x.option_snapshots.toLocaleString()} option snapshots`:''}${x.error?' · '+x.error:''}`;const m=x.summary||{};$('metrics').innerHTML=[['Trades',m.trades],['Net P&L','₹'+fmt(m.pnl)],['Charges','₹'+fmt(m.charges)],['Wins / Losses',`${m.wins||0} / ${m.losses||0}`],['Win rate',`${m.win_rate||0}%`],['Profit factor',m.profit_factor??0],['Open position',x.position?x.position.contract:'None']].map(a=>`<div class="metric"><small>${a[0]}</small><b>${a[1]??0}</b></div>`).join('');const p=x.position;$('openPosition').innerHTML=p?`<table><thead><tr><th>Entry</th><th>Side</th><th>Contract</th><th>Lots (Qty)</th><th>Entry px</th><th>Current px</th><th>Target / Stop</th><th>Unrealized P&amp;L</th><th>Setup · Prob</th></tr></thead><tbody><tr><td>${new Date(p.entry_time).toLocaleTimeString()}</td><td>${p.side}</td><td><b>${p.contract}</b></td><td>${p.lots} (${p.quantity})</td><td>₹${fmt(p.entry_price)}</td><td>₹${fmt(p.current_price)}</td><td>₹${fmt(p.target)} / ₹${fmt(p.stop)}</td><td style="color:${(p.unrealized_pnl||0)>=0?'#34d399':'#fb7185'}">₹${fmt(p.unrealized_pnl)} (${Number(p.unrealized_points||0)>=0?'+':''}${Number(p.unrealized_points||0).toFixed(2)} pts)</td><td>${p.setup||'—'} · ${(Number(p.probability||0)*100).toFixed(1)}%</td></tr></tbody></table>`:'No open position';const audit=x.state?.signal_history||[];$('signals').innerHTML=audit.slice().reverse().map(s=>`<tr><td>${String(s.timestamp||'').slice(11,19)}</td><td>${s.side||'—'}</td><td>${s.probability==null?'—':Number(s.probability).toFixed(4)}</td><td>${Number(s.p_call||0).toFixed(4)}</td><td>${Number(s.p_put||0).toFixed(4)}</td><td>${s.setup||'—'}</td><td>${s.decision||'—'}</td></tr>`).join('');$('trades').innerHTML=(x.trades||[]).map(t=>`<tr><td>${new Date(t.entry_time).toLocaleTimeString()}</td><td>${new Date(t.exit_time).toLocaleTimeString()}</td><td>${t.side}</td><td>${t.contract}</td><td>${t.lots||1} (${t.quantity??''})</td><td>${fmt(t.entry_price)}</td><td>${fmt(t.exit_price)}</td><td>${fmt(t.points)}</td><td>${fmt(t.charges)}</td><td>${fmt(t.net_pnl)}</td><td>${t.exit_reason}</td></tr>`).join('');if(x.processed!==lastProgress&&x.candles?.length){const bars=x.candles.map(b=>({time:Math.floor(replayChartTime(b.timestamp)/1000),open:b.open,high:b.high,low:b.low,close:b.close})).filter(b=>Number.isFinite(b.time));const unique=Object.values(Object.fromEntries(bars.map(b=>[b.time,b]))).sort((a,b)=>a.time-b.time);series.setData(unique);lastProgress=x.processed;}}catch(e){$('status').textContent=e.message;}}
init().catch(e=>$('status').textContent=e.message);
</script></body></html>"""


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8765)
