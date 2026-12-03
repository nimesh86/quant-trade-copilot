"""
Quant Core: Smart Strike & Capital Optimizer.
─────────────────────────────────────────────────────────────────────────────
Dynamically evaluates the option strike spectrum (ITM, ATM, OTM1..OTM4)
and determines the optimal strike selection and lot allocation based on:
1. Available Capital & Cash Affordability (supports ₹5k budget up to ₹10L+).
2. Greek Physics: Delta responsiveness, Gamma acceleration, Theta decay per minute.
3. Expiry Decay Penalty: DTE awareness (penalizes far OTM near expiry).
4. Realistic Indian Statutory Charges (STT, GST, Exchange fee, SEBI, Brokerage).
5. Compares single strikes vs split baskets, strictly favoring single strike
   unless a basket produces > 10% higher Net PnL after double order fees.
─────────────────────────────────────────────────────────────────────────────
"""
import math
from datetime import datetime, date, timedelta
from typing import Dict, Any, List, Optional, Tuple

try:
    from .option_pricing import (
        black_scholes_price,
        black_76_price,
        calculate_option_greeks,
        estimate_option_premium,
        get_canonical_contract_info,
    )
    from .option_resolver import OptionResolver
    from .costs import CostCalculator
except ImportError:
    from option_pricing import (
        black_scholes_price,
        black_76_price,
        calculate_option_greeks,
        estimate_option_premium,
        get_canonical_contract_info,
    )
    from option_resolver import OptionResolver
    from costs import CostCalculator


class SmartStrikeOptimizer:
    """
    Quantitative Strike & Capital Allocation Optimizer.
    Finds the highest net-profit strike factoring in Greek velocity, time decay,
    statutory charges, and strict capital gating.
    """

    # Default expected underlying moves if not provided by strategy
    DEFAULT_EXPECTED_MOVES: Dict[str, Tuple[float, float]] = {
        "NIFTY": (35.0, 18.0),       # (Target move pts, SL move pts)
        "NIFTY 50": (35.0, 18.0),
        "BANKNIFTY": (120.0, 60.0),
        "SENSEX": (140.0, 70.0),
        "CRUDEOIL": (45.0, 20.0),
        "GOLD": (250.0, 120.0),
        "GOLDM": (250.0, 120.0),
        "NATURALGAS": (4.5, 2.2),
    }

    # Typical implied volatilities by asset
    DEFAULT_IV: Dict[str, float] = {
        "NIFTY": 0.135,
        "NIFTY 50": 0.135,
        "BANKNIFTY": 0.165,
        "SENSEX": 0.135,
        "CRUDEOIL": 0.380,
        "GOLD": 0.150,
        "GOLDM": 0.150,
        "NATURALGAS": 0.550,
    }

    @classmethod
    def get_dte(cls, current_dt: datetime, expiry_date: date) -> float:
        """Calculates exact continuous Days to Expiry (DTE)."""
        # Ensure timezone-naive comparison
        if hasattr(current_dt, "tz_localize") and getattr(current_dt, "tzinfo", None) is not None:
            curr_naive = current_dt.tz_localize(None)
        elif hasattr(current_dt, "tzinfo") and current_dt.tzinfo is not None:
            curr_naive = current_dt.replace(tzinfo=None)
        else:
            curr_naive = current_dt

        if isinstance(expiry_date, str):
            try:
                expiry_date = datetime.strptime(expiry_date[:10], "%Y-%m-%d").date()
            except Exception:
                expiry_date = curr_naive.date() + timedelta(days=2)

        exp_datetime = datetime.combine(expiry_date, datetime.min.time()).replace(hour=15, minute=30)
        diff_seconds = (exp_datetime - curr_naive).total_seconds()
        dte = max(0.01, diff_seconds / 86400.0)
        return round(dte, 4)

    _HIST_CANDLE_CACHE: Dict[Tuple[str, str], Dict[str, float]] = {}
    _DB_PROBE_FAILED: bool = False

    @classmethod
    def _lookup_historical_option_price(
        cls,
        und_key: str,
        strike_k: float,
        opt_type: str,
        contract_sym: str,
        current_dt: datetime,
    ) -> Tuple[float, str]:
        """Look up cached real historical option price from TimescaleDB if available."""
        if cls._DB_PROBE_FAILED:
            return 0.0, ""
        d_str = current_dt.strftime("%Y-%m-%d")
        min_key = current_dt.strftime("%Y-%m-%d %H:%M")
        cache_key = (contract_sym, d_str)
        if cache_key not in cls._HIST_CANDLE_CACHE:
            day_map: Dict[str, float] = {}
            try:
                import os
                import psycopg2
                db_url = os.environ.get("DB_URL") or "postgresql://postgres:postgres@localhost:5432/trading"
                conn = psycopg2.connect(db_url, connect_timeout=1)
                try:
                    cur = conn.cursor()
                    for tbl in ("option_minute_candles", "minute_candles"):
                        cur.execute(
                            f"""
                            SELECT timestamp, close FROM {tbl}
                            WHERE symbol = %s
                              AND timestamp >= %s::timestamptz
                              AND timestamp < (%s::date + INTERVAL '1 day')::timestamptz
                              AND close > 0
                            ORDER BY timestamp ASC
                            """,
                            (contract_sym, f"{d_str} 00:00:00+05:30", d_str),
                        )
                        rows = cur.fetchall()
                        if rows:
                            for ts_c, c_px in rows:
                                ts_naive = ts_c.replace(tzinfo=None) if getattr(ts_c, "tzinfo", None) else ts_c
                                day_map[ts_naive.strftime("%Y-%m-%d %H:%M")] = float(c_px)
                            break
                    if not day_map:
                        cur.execute(
                            """
                            SELECT date_trunc('minute', timestamp) AS m, AVG(price)
                            FROM tick_data
                            WHERE symbol LIKE %s AND symbol LIKE %s AND symbol LIKE %s
                              AND timestamp >= %s::timestamptz
                              AND timestamp < (%s::date + INTERVAL '1 day')::timestamptz
                              AND price > 0
                            GROUP BY m ORDER BY m ASC
                            """,
                            (f"{und_key}%", f"% {int(float(strike_k))} %", f"%{opt_type}", f"{d_str} 00:00:00+05:30", d_str),
                        )
                        for ts_c, c_px in cur.fetchall():
                            ts_naive = ts_c.replace(tzinfo=None) if getattr(ts_c, "tzinfo", None) else ts_c
                            day_map[ts_naive.strftime("%Y-%m-%d %H:%M")] = float(c_px)
                finally:
                    conn.close()
            except Exception:
                cls._DB_PROBE_FAILED = True
                return 0.0, ""
            cls._HIST_CANDLE_CACHE[cache_key] = day_map
        px = cls._HIST_CANDLE_CACHE.get(cache_key, {}).get(min_key, 0.0)
        if px > 0:
            return round(float(px), 2), "HISTORICAL_REAL_OPTION"
        return 0.0, ""

    @classmethod
    def optimize_strike_selection(
        cls,
        underlying: str,
        spot_price: float,
        direction: str,
        current_dt: datetime,
        available_capital: float,
        total_capital: Optional[float] = None,
        sizing_mode: str = "compounding_7pct",
        expected_spot_move_pts: Optional[float] = None,
        expected_sl_spot_pts: Optional[float] = None,
        expected_hold_mins: float = 25.0,
        broker_adapter: Optional[Any] = None,
        use_live_bus: bool = False,
        allow_basket: bool = False,
    ) -> Dict[str, Any]:
        """
        Evaluates the strike spectrum and selects the optimal option contract & lot size.

        Returns:
            Dictionary with the winning strike, contract details, lots, target/SL,
            expected profit, charges, ROI, and full comparison table.
        """
        und_norm = (underlying or "NIFTY").upper().replace(" ", "").replace("_", "")
        if "NIFTY50" in und_norm or und_norm == "NIFTY":
            und_key = "NIFTY"
        elif "CRUDE" in und_norm:
            und_key = "CRUDEOIL"
        elif "GOLDM" in und_norm:
            und_key = "GOLDM"
        elif "GOLD" in und_norm:
            und_key = "GOLD"
        elif "BANK" in und_norm:
            und_key = "BANKNIFTY"
        elif "SENSEX" in und_norm:
            und_key = "SENSEX"
        else:
            und_key = "NIFTY"

        avail_cap = max(0.0, float(available_capital))
        tot_cap = max(avail_cap, float(total_capital if total_capital is not None else avail_cap))
        step_size = OptionResolver.get_step_size(und_key)
        lot_size = OptionResolver.get_lot_size(und_key)
        is_futures = und_key in ("CRUDEOIL", "GOLD", "GOLDM", "NATURALGAS")

        is_call = direction.upper() in ("CALL", "CE", "BUY_CE", "BULLISH", "LONG")
        opt_type = "CE" if is_call else "PE"

        # 1. Resolve Target and SL moves in underlying spot points
        def_tgt, def_sl = cls.DEFAULT_EXPECTED_MOVES.get(und_key, (35.0, 18.0))
        tgt_pts = float(expected_spot_move_pts or def_tgt)
        sl_pts = float(expected_sl_spot_pts or def_sl)

        # 2. Resolve ATM strike & Expiry date
        atm_strike = OptionResolver.resolve_atm_strike(spot_price, und_key)
        exp_date_str = OptionResolver.resolve_expiry_date(current_dt, und_key)
        try:
            exp_date_obj = datetime.strptime(exp_date_str[:10], "%Y-%m-%d").date()
        except Exception:
            exp_date_obj = current_dt.date() + timedelta(days=2)

        dte = cls.get_dte(current_dt, exp_date_obj)
        sigma = cls.DEFAULT_IV.get(und_key, 0.135)
        r = 0.0 if und_key in ("NIFTY", "SENSEX", "BANKNIFTY") else 0.07

        # 3. Generate Candidate Strike Spectrum (-2 steps ITM to +10 steps OTM for budget accessibility)
        # For CE: Strike = ATM + (offset * step)  [negative offset = ITM, positive = OTM]
        # For PE: Strike = ATM - (offset * step)  [negative offset = ITM, positive = OTM]
        candidate_offsets = [-2, -1, 0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
        candidates: List[Dict[str, Any]] = []

        for offset in candidate_offsets:
            if is_call:
                strike_k = atm_strike + (offset * step_size)
            else:
                strike_k = atm_strike - (offset * step_size)

            if strike_k <= 0:
                continue

            tier_name = (
                "Deep ITM (-2)" if offset == -2 else
                "Near ITM (-1)" if offset == -1 else
                "ATM (0)" if offset == 0 else
                f"OTM (+{offset})"
            )

            # Contract symbol formatting
            contract_sym = OptionResolver.build_contract_symbol(
                und_key, strike_k, opt_type, exp_date_str
            )

            # Greek calculation
            T_years = max(0.001, dte / 365.0)
            greeks = calculate_option_greeks(
                underlying_price=spot_price,
                strike=strike_k,
                T=T_years,
                r=r,
                sigma=sigma,
                option_type=opt_type,
                is_futures=is_futures
            )

            # Theoretical pricing
            if is_futures:
                theo_prem = black_76_price(
                    F=spot_price, K=strike_k, T=T_years, r=r, sigma=sigma, option_type=opt_type
                )
            else:
                theo_prem = black_scholes_price(
                    S=spot_price, K=strike_k, T=T_years, r=r, sigma=sigma, option_type=opt_type
                )

            # Live tick bus pricing check if enabled
            live_bus_px = 0.0
            if use_live_bus:
                try:
                    from trading_engine.web.contract_data_manager import get_live_price_from_bus
                    live_bus_px = float(get_live_price_from_bus(contract_sym) or 0.0)
                except Exception:
                    pass

            if live_bus_px > 0:
                prem = live_bus_px
                pricing_source = "LIVE_TICK_BUS"
            else:
                hist_px, hist_src = cls._lookup_historical_option_price(
                    und_key, strike_k, opt_type, contract_sym, current_dt
                )
                if hist_px > 0:
                    prem = hist_px
                    pricing_source = hist_src
                else:
                    prem = max(0.50, float(theo_prem))
                    pricing_source = "BLACK_SCHOLES_GREEKS"
            delta = abs(float(greeks.get("delta", 0.50)))
            gamma = float(greeks.get("gamma", 0.001))
            daily_theta = abs(float(greeks.get("theta", 5.0)))  # theta per day in points

            # Intraday Theta decay for expected holding period
            # 1 trading day = 375 minutes (NSE 09:15-15:30)
            hold_fraction_of_day = min(1.0, max(0.01, expected_hold_mins / 375.0))
            decay_pts = daily_theta * hold_fraction_of_day

            # Option Target move: Delta * SpotMove + 0.5 * Gamma * SpotMove^2 - ThetaDecay
            opt_tgt_gain = (delta * tgt_pts) + (0.5 * gamma * tgt_pts * tgt_pts) - decay_pts
            opt_tgt_gain = max(0.50, round(opt_tgt_gain, 2))
            opt_tgt_px = round(prem + opt_tgt_gain, 2)

            # Option SL move: Delta * SLMove + ThetaDecay (decay worsens the loss)
            opt_sl_loss = (delta * sl_pts) + decay_pts
            opt_sl_loss = min(prem * 0.90, max(1.0, round(opt_sl_loss, 2)))
            opt_sl_px = round(max(0.05, prem - opt_sl_loss), 2)

            cost_per_lot = round(prem * lot_size, 2)
            affordable = (cost_per_lot <= avail_cap)
            max_affordable_lots = int(avail_cap // cost_per_lot) if cost_per_lot > 0 else 0

            # Compute Sizing (Lots) for this strike
            if not affordable or max_affordable_lots <= 0:
                n_lots = 0
            elif sizing_mode == "fixed_1":
                n_lots = 1
            elif sizing_mode == "conservative":
                usable_cap = avail_cap * 0.85
                aff_bracket = int(usable_cap // cost_per_lot)
                if avail_cap < 50000:
                    desired = 1
                elif avail_cap < 100000:
                    desired = 2
                elif avail_cap < 200000:
                    desired = 4
                elif avail_cap < 500000:
                    desired = 7
                else:
                    desired = 10
                n_lots = max(1, min(desired, max_affordable_lots))
            elif sizing_mode == "compounding_4pct":
                risk_budget = tot_cap * 0.04
                risk_per_lot = opt_sl_loss * lot_size
                desired = int(risk_budget // risk_per_lot) if risk_per_lot > 0 else 1
                n_lots = max(1, min(max_affordable_lots, min(100, max(1, desired))))
            else:
                # Default: compounding_7pct
                risk_budget = tot_cap * 0.07
                risk_per_lot = (opt_sl_loss * lot_size) + 40.0
                desired = int(risk_budget // risk_per_lot) if risk_per_lot > 0 else 1
                n_lots = max(1, min(max_affordable_lots, min(300, max(1, desired))))

            # Enforce hard affordability
            n_lots = min(n_lots, max_affordable_lots)

            # Calculate financials
            qty = n_lots * lot_size
            cost_deployed = round(n_lots * cost_per_lot, 2)
            gross_profit = round(qty * opt_tgt_gain, 2) if n_lots > 0 else 0.0
            gross_loss = round(qty * opt_sl_loss, 2) if n_lots > 0 else 0.0

            # Round-trip statutory charges via CostCalculator
            if n_lots > 0:
                n_slices = max(1, int(math.ceil(n_lots / OptionResolver.get_freeze_lots(und_key))))
                charge_obj = CostCalculator.calculate_charges(
                    entry_price=prem,
                    exit_price=opt_tgt_px,
                    units=qty,
                    n_slices=n_slices,
                    lots=n_lots,
                    lot_size=lot_size,
                    symbol=und_key,
                    exchange=("BSE" if und_key == "SENSEX" else "NSE"),
                    is_option=True
                )
                charges = round(charge_obj.total, 2)
            else:
                charges = 0.0

            net_profit = round(gross_profit - charges, 2) if n_lots > 0 else 0.0
            net_loss = round(gross_loss + charges, 2) if n_lots > 0 else 0.0
            roi_pct = round((net_profit / cost_deployed) * 100.0, 2) if cost_deployed > 0 else 0.0

            # 4. Objective Scoring: Expected Net PnL with DTE & Delta Risk Penalties
            # - DTE penalty: on expiry day (DTE <= 0.5), severe decay penalty on OTM options
            # - Delta penalty: penalizes low delta (< 0.25) where responsiveness is sluggish
            if dte <= 0.5:
                # Expiry day: Theta decay is fatal for OTM
                dte_factor = max(0.10, 1.0 - (offset * 0.25)) if offset > 0 else 1.05
            elif dte <= 1.5:
                dte_factor = max(0.50, 1.0 - (offset * 0.10)) if offset > 0 else 1.02
            else:
                # Normal days (DTE >= 2): OTM options have great leverage with minimal theta risk
                dte_factor = 1.0 + (0.05 * min(2, offset)) if offset > 0 else 0.98

            delta_factor = min(1.0, delta / 0.35)  # Penalize delta below 0.35
            profit_risk_ratio = (net_profit / max(1.0, net_loss)) if net_loss > 0 else 1.0

            if n_lots > 0 and net_profit > 0:
                utility_score = round(net_profit * dte_factor * delta_factor * (profit_risk_ratio ** 0.3), 2)
            else:
                utility_score = -999.0 if not affordable else -100.0

            candidates.append({
                "strike": strike_k,
                "tier": tier_name,
                "offset": offset,
                "contract_symbol": contract_sym,
                "expiry_date": exp_date_str,
                "premium": prem,
                "pricing_source": pricing_source,
                "cost_1_lot": cost_per_lot,
                "affordable": affordable,
                "lots": n_lots,
                "units": qty,
                "capital_required": cost_deployed,
                "delta": delta,
                "gamma": gamma,
                "theta": daily_theta,
                "target_pts": opt_tgt_gain,
                "target_price": opt_tgt_px,
                "sl_pts": opt_sl_loss,
                "sl_price": opt_sl_px,
                "gross_profit": gross_profit,
                "charges": charges,
                "net_profit": net_profit,
                "net_loss": net_loss,
                "roi_pct": roi_pct,
                "utility_score": utility_score,
                "dte": dte,
            })

        # Filter affordable candidates with positive lots
        affordable_candidates = [c for c in candidates if c["affordable"] and c["lots"] > 0]

        # 5. Optional Split / Basket Portfolio Evaluation
        # Compares 1 lot Strike A + 1 lot Strike B vs Single Strike
        basket_option = None
        if allow_basket and len(affordable_candidates) >= 2 and avail_cap >= 8000.0:
            # Try combining ATM (or Near ITM) with OTM1
            c_atm = next((c for c in affordable_candidates if c["offset"] == 0), None)
            c_otm = next((c for c in affordable_candidates if c["offset"] == 1), None)

            if c_atm and c_otm:
                basket_cost = c_atm["cost_1_lot"] + c_otm["cost_1_lot"]
                if basket_cost <= avail_cap:
                    b_gross = (lot_size * c_atm["target_pts"]) + (lot_size * c_otm["target_pts"])
                    # 2 separate orders = double order charges
                    b_charges = round(c_atm["charges"] + c_otm["charges"] + 40.0, 2)
                    b_net = round(b_gross - b_charges, 2)
                    b_roi = round((b_net / basket_cost) * 100.0, 2)
                    basket_option = {
                        "is_basket": True,
                        "type": "SPLIT_BASKET_2_STRIKES",
                        "strike_1": c_atm["strike"],
                        "strike_2": c_otm["strike"],
                        "contract_1": c_atm["contract_symbol"],
                        "contract_2": c_otm["contract_symbol"],
                        "lots_1": 1,
                        "lots_2": 1,
                        "total_lots": 2,
                        "total_units": lot_size * 2,
                        "capital_required": basket_cost,
                        "expected_gross_profit": b_gross,
                        "statutory_charges": b_charges,
                        "expected_net_profit": b_net,
                        "roi_pct": b_roi,
                        "utility_score": round(b_net * 0.95, 2),  # 5% complexity penalty
                    }

        # 6. Select the Winning Strike Allocation
        if not affordable_candidates:
            # No strike fits within available balance
            cheapest = min(candidates, key=lambda c: c["cost_1_lot"])
            return {
                "success": False,
                "reason": (
                    f"Insufficient capital. Cheapest option strike ({cheapest['tier']} @ ₹{cheapest['premium']:.2f}) "
                    f"requires ₹{cheapest['cost_1_lot']:,.2f}, but available balance is only ₹{avail_cap:,.2f}."
                ),
                "available_capital": avail_cap,
                "candidates": candidates,
                "selected": None
            }

        # Sort affordable candidates by utility score descending
        affordable_candidates.sort(key=lambda c: c["utility_score"], reverse=True)
        best_single = affordable_candidates[0]

        # Strictly check if basket significantly outperforms (> 10% higher Net PnL)
        selected_winner = best_single
        is_split_winner = False
        if basket_option and basket_option["expected_net_profit"] > (best_single["net_profit"] * 1.10):
            selected_winner = basket_option
            is_split_winner = True

        return {
            "success": True,
            "underlying": und_key,
            "direction": direction,
            "spot_price": spot_price,
            "dte": dte,
            "available_capital": avail_cap,
            "is_basket": is_split_winner,
            "selected": selected_winner,
            "best_single": best_single,
            "basket_candidate": basket_option,
            "candidates": candidates,
        }
