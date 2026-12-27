# System Architecture Specification & Flowchart

> **CRITICAL RULE**: This architectural model is the single source of truth for the entire platform. It must be strictly adhered to across all implementations until explicitly changed by the user.

---

## 1. System Architecture Flowchart

```mermaid
flowchart TB
    %% -------------------------------------------------------------
    %% CLIENT SURFACES
    %% -------------------------------------------------------------
    subgraph UserControlled ["🧑 User-Driven Interfaces (Interactive)"]
        direction LR
        UI_MAIN["🖥️ Main App Backtest Page<br/><i>(User selects Date, Index, Strike, Capital)</i>"]
        VS_EXT["💻 Quant Studio VS Code<br/><i>(User tests indicator scripts on demand)</i>"]
    end

    subgraph PassiveObserver ["👁️ Read-Only Observer (Telemetry)"]
        LIVE_UI["📊 Dashboard Live Monitor<br/><i>(Displays live status, open P&L, background activity)</i>"]
    end

    %% -------------------------------------------------------------
    %% ENGINES LAYER
    %% -------------------------------------------------------------
    subgraph ExecutionLayer ["Engine Execution Layer"]
        subgraph BT_ENGINE ["🎯 Layer B: Backtest Engine (On-Demand)"]
            direction TB
            BT_INPUT["User Parameter Ingestion<br/>(Specific Date Range, Index, Strategy)"]
            BT_FEEDER["Historical Feeder<br/>(Cloud VPS kesarisoft.com / Local Cache)"]
            BT_SIM["Bar-by-Bar Replayer & Metric Engine<br/>(Generates Scorecard, Equity Curve, Ledger)"]
            BT_INPUT --> BT_FEEDER --> BT_SIM
        end

        subgraph LIVE_DAEMON ["⚡ Layer C: Autonomous Background Engine (24/7 Daemon)"]
            direction TB
            SCANNER["Market Opportunity Scanner<br/>(Monitors NIFTY, SENSEX, BANKNIFTY, GOLD)"]
            VOL_PRED["Volatility & Predictability Engine<br/>(Identifies which index has optimal edge)"]
            AUTO_EXEC["Autonomous Execution Engine<br/>(Paper or Live Broker Orders)"]
            AUTO_GUARD["Sub-Second Risk Guardian<br/>(Hard Stops, Trailing SL, Global Circuit Breaker)"]
            
            SCANNER -->|"Rank by Edge"| VOL_PRED
            VOL_PRED -->|"Auto-Select Asset"| AUTO_EXEC
            AUTO_EXEC <--> AUTO_GUARD
        end
    end

    %% -------------------------------------------------------------
    %% SHARED QUANT CORE LAYER
    %% -------------------------------------------------------------
    subgraph QuantCore ["💎 Layer A: Unified Quant Core (Single Source of Truth)"]
        direction TB
        CORE_STRAT["Strategy & Signal Logic<br/>(Opt+VIX Scale-Free: puredir_v3, active_cb, cfg2)"]
        CORE_CONTRACTS["Option Strike & Contract Selector<br/>(Delta Modeling, Expiry & Strike Resolver)"]
        CORE_RISK["Position Sizing & Capital Allocation<br/>(Strict Risk-per-Trade & Drawdown Limits)"]
        CORE_LIFE["Trade Lifecycle Engine<br/>(Entry Criteria, Targets, SL, Trailing Rules)"]
        CORE_COST["Regulatory Cost Calculator<br/>(STT, Exchange Charges, GST, Brokerage)"]
    end

    %% -------------------------------------------------------------
    %% DATA & BROKER CONNECTIONS
    %% -------------------------------------------------------------
    subgraph ExternalFeeds ["External Market Infrastructure"]
        VPS["🌐 Cloud VPS Gateway (kesarisoft.com)"]
        BROKER_WS["⚡ Live Broker Feeds (Zerodha / ICICI Direct / MCX)"]
        ORDERS["💼 Broker Order APIs (KiteConnect / Breeze)"]
    end

    %% -------------------------------------------------------------
    %% CONNECTIONS & FLOWS
    %% -------------------------------------------------------------
    %% 1. Interactive Backtest Flow (User DRIVES the engine)
    UI_MAIN ==>|"1. User Triggers Parameters"| BT_INPUT
    VS_EXT ==>|"1. Developer Triggers Script"| BT_INPUT
    VPS -->|"Pulls Historical Candles"| BT_FEEDER
    BT_SIM ==>|"Returns Scorecard & Ledger"| UI_MAIN
    BT_SIM ==>|"Returns Scorecard & Ledger"| VS_EXT

    %% 2. Shared Core Bindings (Zero Strategy Drift)
    BT_SIM ==>|"Uses Unified Math"| QuantCore
    AUTO_EXEC ==>|"Uses EXACT Same Math"| QuantCore
    AUTO_GUARD ==>|"Uses EXACT Same Math"| QuantCore

    %% 3. Autonomous Live Daemon Flow (Self-governing, 0 UI dependence)
    BROKER_WS -->|"Continuous Market Ticks"| SCANNER
    AUTO_EXEC -->|"Dispatches Real / Paper Trades"| ORDERS

    %% 4. Read-Only Telemetry (Engine notifies UI, UI never controls trade selection)
    AUTO_EXEC -.->|"Pushes Live Events / Telemetry (Observer only)"| LIVE_UI
    AUTO_GUARD -.->|"Broadcasts Risk Alerts"| LIVE_UI
```

---

## 2. Core Architectural Principles

### A. Backtest Engine (Layer B) — Interactive & User-Driven
- **Trigger**: Explicitly initiated on demand by the human user.
- **Client Interfaces**:
  1. **Main Web Application (`index.html` Backtest Page)**
  2. **Quant Studio (VS Code Extension)**
- **User Parameters**: Date Range, Index/Symbol (`NIFTY50`, `BANKNIFTY`, `SENSEX`), Segment (`NSE`), Option Strike Type (`CE/PE/ATM`), Initial Capital, Strategy (`optvix_puredir_v3`, `optvix_sf_active_cb`, `optvix_sf_cfg2`, etc.).
- **Output**: Standardized Scorecard (Net P&L, Win Rate, Profit Factor, Max Drawdown, ROI %, Charges), Equity Curve time series, and granular Trade Ledger.

### B. Autonomous Live & Paper Trading (Layer C) — 100% Background Daemon
- **Zero UI Dependency**: The live daemon runs autonomously 24/7 in the background regardless of whether any browser or VS Code window is open.
- **Hands-Off Execution**: The human does **NOT** select the index, asset, or option strike in real time.
- **Autonomous Market Scanner**: Continuously monitors the entire universe (`NIFTY`, `BANKNIFTY`, `SENSEX`, `GOLD`, etc.).
- **Predictability & Volatility Engine**: Identifies and ranks which instrument has optimal conviction and edge before taking any trade.
- **UI Relationship**: The Dashboard is strictly a **passive read-only telemetry observer** displaying live P&L, background activity, and risk guardian alerts.

### C. Unified Quant Core (Layer A) — Shared Single Source of Truth
- **Strict Reuse**: Both Layer B (Backtest) and Layer C (Autonomous Live Engine) import and execute the **exact same math**:
  - Strike selection and option delta modeling (`contracts.py`)
  - Capital allocation and lot sizing (`position_sizer.py`)
  - Trade lifecycle, SL, trailing stops, session square-offs (`lifecycle.py`)
  - Indian regulatory cost model (`costs.py`)
  - Signal evaluation (`signal_evaluator.py`)
- **Zero Strategy Drift**: Guarantees that backtested performance exactly reflects live execution behavior.
