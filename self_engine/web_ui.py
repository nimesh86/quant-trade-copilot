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
def api_paper_funds():
    from self_engine.paper_trading import paper_trader
    return paper_trader.funds()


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
            candles.append({"time": int(ts.timestamp()), **{k: float(b[k]) for k in ("open", "high", "low", "close")}})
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
        return await paper_simulation.start(
            str(payload.get("date", "")), str(payload.get("start_time", "09:15")),
            str(payload.get("end_time", "15:30")), float(payload.get("speed", 60)),
            payload.get("config") or {},
        )
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/paper-simulation/stop")
async def api_paper_simulation_stop():
    from self_engine.paper_simulation import paper_simulation
    return await paper_simulation.stop()


@app.websocket("/dbws")
async def dbws(websocket: WebSocket, date: str, start: str = "09:15", end: str = "15:30", speed: float = 60):
    """Replay historical spot and ATM option bars as a paced websocket market feed."""
    await websocket.accept()
    try:
        from self_engine.dbws import load_dbws_packets, pace_seconds
        delay = pace_seconds(speed)
        packets, _ = await asyncio.to_thread(load_dbws_packets, date, start, end)
        await websocket.send_json({"type": "DBWS_INIT", "date": date, "total": len(packets), "speed": speed})
        for packet in packets:
            await websocket.send_json(packet)
            if delay:
                await asyncio.sleep(delay)
        await websocket.send_json({"type": "DBWS_COMPLETE", "total": len(packets)})
    except WebSocketDisconnect:
        return
    except Exception as exc:
        try:
            await websocket.send_json({"type": "DBWS_ERROR", "message": str(exc)})
        except Exception:
            pass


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
    items = []
    for p in model_files:
        mtype = "xgboost" if p.suffix == ".joblib" else "catboost"
        meta_path = p.with_name(f"{p.stem}_meta.json")
        label = p.name
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text())
                sc = meta.get("scorecard", {})
                va = meta.get("val_accuracy")
                hc55 = sc.get("high_conf_055_precision")
                parts = [p.name]
                if va is not None:
                    parts.append(f"Val={va*100:.1f}%")
                if hc55 is not None:
                    parts.append(f"HC55={hc55*100:.1f}%")
                label = " | ".join(parts)
            except Exception:
                pass
        items.append({"filename": p.name, "path": str(p), "model_type": mtype, "label": label})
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
            "symbol": res["symbol"],
            "mode": res["mode"],
            "start": res["start"],
            "end": res["end"],
            "lots": res["lots"],
            "qty": res["qty"],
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
        <select id="modelVersion" style="min-width:300px;" onchange="onModelVersionChange()"></select>
      </label>
      <button onclick="refreshModelList()">↻</button>
      <input type="hidden" id="model" value="xgboost" />
      <label>Symbol: <input id="symbol" value="NIFTY" size="7" /></label>
      <label>Start: <input id="start" type="date" value="2026-11-25" /></label>
      <label>End: <input id="end" type="date" value="2026-11-25" /></label>
      <label>Mode:
        <select id="mode">
          <option value="option">option</option>
          <option value="spot">spot</option>
        </select>
      </label>
      <label>Target: <input id="target" type="number" step="0.5" value="40" /></label>
      <label>SL: <input id="sl" type="number" step="0.5" value="15" /></label>
      <label>Prob: <input id="prob" type="number" step="0.01" value="0.48" /></label>
      <label>Lots: <input id="lots" type="number" min="1" value="1" /></label>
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
      <button id="runBtn" onclick="runBacktest()">Run Backtest</button>
      <span id="status"></span>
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
          <th>#</th><th>Entry Time</th><th>Exit Time</th><th>Dir</th><th>Contract</th>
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

    async function refreshModelList() {
      try {
        const resp = await fetch('/api/models');
        const res = await resp.json();
        const sel = document.getElementById('modelVersion');
        const models = res.models || [];
        sel.innerHTML = models.length
          ? models.map(m => `<option value="${m.filename}" data-type="${m.model_type}">${m.label}</option>`).join('')
          : '<option value="">(no trained models found)</option>';
        onModelVersionChange();
      } catch (e) {}
    }

    function onModelVersionChange() {
      const sel = document.getElementById('modelVersion');
      const opt = sel.options[sel.selectedIndex];
      if (opt && opt.dataset.type) {
        document.getElementById('model').value = opt.dataset.type;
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
      btn.disabled = true;
      status.textContent = 'Running...';

      const payload = {
        model: document.getElementById('model').value,
        model_path: document.getElementById('modelVersion').value || null,
        symbol: document.getElementById('symbol').value,
        start: document.getElementById('start').value,
        end: document.getElementById('end').value,
        mode: document.getElementById('mode').value,
        target: parseFloat(document.getElementById('target').value),
        sl: parseFloat(document.getElementById('sl').value),
        prob: parseFloat(document.getElementById('prob').value),
        lots: parseInt(document.getElementById('lots').value || '1', 10),
        capital: numOrNull('capital'),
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
        renderLoadedData(data, 'Done');
      } catch (err) {
        status.textContent = 'Error: ' + err.message;
      } finally {
        btn.disabled = false;
      }
    }

    refreshModelList();
    refreshSavedList();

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
    return HTML_PAGE.replace("<body>", '<body><div style="position:fixed;right:12px;top:10px;z-index:99"><a href="/paper" style="background:#1d4ed8;color:white;padding:9px 12px;border-radius:8px;text-decoration:none;font:13px sans-serif">Open Paper Trading</a></div>', 1)


@app.get("/paper", response_class=HTMLResponse)
def paper_index():
    if not PAPER_UI_PATH.exists():
        raise HTTPException(status_code=500, detail="Paper Trading UI is missing")
    return PAPER_UI_PATH.read_text()


@app.get("/simulation", response_class=HTMLResponse)
def paper_simulation_index():
    return PAPER_SIMULATION_HTML


PAPER_SIMULATION_HTML = r"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Self Engine · Paper Simulation</title><script src="https://unpkg.com/lightweight-charts@4.2.0/dist/lightweight-charts.standalone.production.js"></script>
<style>
body{margin:0;background:#080d18;color:#e8eef8;font:14px system-ui,sans-serif}.shell{max-width:1450px;margin:auto;padding:20px}.row{display:flex;gap:12px;align-items:end;flex-wrap:wrap}.box{background:#101827;border:1px solid #26354b;border-radius:10px;padding:14px;margin:12px 0}label{display:grid;gap:5px;color:#aab9cc;font-size:12px}input,select,button{background:#0b1321;color:#e8eef8;border:1px solid #34445b;border-radius:7px;padding:9px}button{cursor:pointer;background:#1d4ed8}button.stop{background:#9f1239}.field{min-width:130px}.field.model{min-width:290px}#chart{height:390px}.metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:9px}.metric{background:#141f31;padding:12px;border-radius:8px}.metric small{display:block;color:#9aacc1}.metric b{font-size:20px}table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:9px;border-bottom:1px solid #26354b}#status{color:#93c5fd}a{color:#60a5fa}
</style></head><body><div class="shell"><header class="row" style="justify-content:space-between"><div><h2>Paper Simulation · Historical DBWS</h2><div>Replays stored NIFTY spot and ATM CE/PE data through the isolated live paper strategy.</div></div><nav><a href="/paper">Live Paper Trading</a> · <a href="/">Backtest</a></nav></header>
<section class="box"><div class="row">
<label class="field">Session date<input id="date" type="date"></label><label class="field">Start time<input id="start" type="time" value="09:15"></label><label class="field">End time<input id="end" type="time" value="15:30"></label>
<label class="field">Replay speed · minutes/sec<input id="speed" type="number" min="0.1" step="1" value="60"></label><label class="field model">CatBoost model<select id="model"></select></label>
<label class="field">Trade instrument<select id="mode"><option value="option">ATM Option (default)</option><option value="spot">Spot</option></select></label><label class="field">Probability<input id="prob" type="number" min="0.01" max="0.99" step="0.01" value="0.48"></label>
<label class="field">Target points<input id="target" type="number" step="0.5" value="40"></label><label class="field">Stop points<input id="stop" type="number" step="0.5" value="40"></label><label class="field">Cooldown candles<input id="cooldown" type="number" step="1" value="5"></label>
<button onclick="startSim()">Start simulation</button><button class="stop" onclick="stopSim()">Stop</button></div><p id="status">Ready. This replay does not alter the live paper account.</p></section>
<section class="box"><div id="chart"></div></section><section class="box metrics" id="metrics"></section>
<section class="box"><h3>Simulation trades</h3><div style="overflow:auto"><table><thead><tr><th>Entry</th><th>Exit</th><th>Side</th><th>Contract</th><th>Entry px</th><th>Exit px</th><th>Points</th><th>Charges</th><th>Net P&amp;L</th><th>Reason</th></tr></thead><tbody id="trades"></tbody></table></div></section></div>
<script>
let chart,series,lastProgress=-1; const $=id=>document.getElementById(id);
function initChart(){chart=LightweightCharts.createChart($('chart'),{layout:{background:{color:'#101827'},textColor:'#cbd5e1'},grid:{vertLines:{color:'#1e293b'},horzLines:{color:'#1e293b'}},timeScale:{timeVisible:true,secondsVisible:false},rightPriceScale:{borderColor:'#334155'}});series=chart.addCandlestickSeries({upColor:'#34d399',downColor:'#fb7185',borderVisible:false,wickUpColor:'#34d399',wickDownColor:'#fb7185'});new ResizeObserver(()=>chart.applyOptions({width:$('chart').clientWidth})).observe($('chart'));}
async function api(url,opt){const r=await fetch(url,opt);const d=await r.json();if(!r.ok)throw Error(d.detail||r.statusText);return d}
async function init(){initChart();$('date').value=new Date().toISOString().slice(0,10);const [cfg,mods]=await Promise.all([api('/api/paper/config'),api('/api/paper/models')]);$('model').innerHTML=mods.models.map(m=>`<option value="${m.filename}">${m.label}</option>`).join('');$('model').value=cfg.model;$('mode').value=cfg.trade_mode;$('prob').value=cfg.probability;$('target').value=cfg.target_points;$('stop').value=cfg.stop_points;$('cooldown').value=cfg.cooldown_bars;await poll();setInterval(poll,700);}
async function startSim(){try{const result=await api('/api/paper-simulation/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({date:$('date').value,start_time:$('start').value,end_time:$('end').value,speed:Number($('speed').value),config:{model:$('model').value,trade_mode:$('mode').value,probability:Number($('prob').value),target_points:Number($('target').value),stop_points:Number($('stop').value),cooldown_bars:Number($('cooldown').value)}})});$('status').textContent=`${result.status} · ${result.date} ${result.start_time}–${result.end_time}`;}catch(e){$('status').textContent=e.message;}}
async function stopSim(){try{const x=await api('/api/paper-simulation/stop',{method:'POST'});$('status').textContent=`${x.status} · stopped`;}catch(e){$('status').textContent=e.message;}}
function fmt(n){return Number(n||0).toLocaleString('en-IN',{minimumFractionDigits:2,maximumFractionDigits:2})}
async function poll(){try{const x=await api('/api/paper-simulation/state');$('status').textContent=`${x.status}${x.date?' · '+x.date:''} · ${x.processed||0}/${x.total||0} candles${x.error?' · '+x.error:''}`;const m=x.summary||{};$('metrics').innerHTML=[['Trades',m.trades],['Net P&L','₹'+fmt(m.pnl)],['Charges','₹'+fmt(m.charges)],['Wins / Losses',`${m.wins||0} / ${m.losses||0}`],['Win rate',`${m.win_rate||0}%`],['Profit factor',m.profit_factor??0],['Open position',x.position?x.position.contract:'None']].map(a=>`<div class="metric"><small>${a[0]}</small><b>${a[1]??0}</b></div>`).join('');$('trades').innerHTML=(x.trades||[]).map(t=>`<tr><td>${new Date(t.entry_time).toLocaleTimeString()}</td><td>${new Date(t.exit_time).toLocaleTimeString()}</td><td>${t.side}</td><td>${t.contract}</td><td>${fmt(t.entry_price)}</td><td>${fmt(t.exit_price)}</td><td>${fmt(t.points)}</td><td>${fmt(t.charges)}</td><td>${fmt(t.net_pnl)}</td><td>${t.exit_reason}</td></tr>`).join('');if(x.processed!==lastProgress&&x.candles?.length){const bars=x.candles.map(b=>({time:Math.floor(new Date(b.timestamp).getTime()/1000),open:b.open,high:b.high,low:b.low,close:b.close})).filter(b=>Number.isFinite(b.time));const unique=Object.values(Object.fromEntries(bars.map(b=>[b.time,b]))).sort((a,b)=>a.time-b.time);series.setData(unique);lastProgress=x.processed;}}catch(e){$('status').textContent=e.message;}}
init().catch(e=>$('status').textContent=e.message);
</script></body></html>"""


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8765)
